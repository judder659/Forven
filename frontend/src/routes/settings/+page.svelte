<script lang="ts">
	import '$lib/components/ui/workspace.css';
	import { onDestroy, onMount, setContext, tick } from 'svelte';
	import { beforeNavigate, goto } from '$app/navigation';
	import { get } from 'svelte/store';

	import { readSettings, settingsRevision } from '$lib/settings/read';
	import { replaceOriginals } from '$lib/settings/values';
	import { focusSettingsSection } from '$lib/settings/navigation';
	import { SETTINGS_AREAS, SETTINGS_MANIFEST, type SettingsAreaId } from '$lib/settings/manifest';
	import { clearDirty, dirtyFields, savingSettings, researchGuard, PROFILE_GUARD, type ProfileGuard } from '$lib/settings/dirty';
	import { STORAGE_GUARD, type StorageGuard } from '$lib/settings/storage';
	import { openWizard } from '$lib/stores/setupWizard';

	import SettingsSidebar from '$lib/components/settings/shell/SettingsSidebar.svelte';
	import SettingsSearch from '$lib/components/settings/shell/SettingsSearch.svelte';

	import SettingsHome from '$lib/components/settings/sections/SettingsHome.svelte';
	import SettingsAreaView from '$lib/components/settings/SettingsAreaView.svelte';
	import ChangedSettingsView from '$lib/components/settings/ChangedSettingsView.svelte';

	const VALID_AREAS: ReadonlySet<string> = new Set(SETTINGS_AREAS.map((a) => a.id));

	// PORT-GATE-1: the Portfolio settings tab exists only while the layer's
	// master switch (System -> Experimental features) is on.

	let activeArea: SettingsAreaId = 'home';
	// "#changed": every field that differs from its default, across all areas.
	let showChanged = false;
	$: areaMeta = SETTINGS_AREAS.find((a) => a.id === activeArea);
	let settings: Record<string, unknown> | null = null;
	let loadError: string | null = null;
	let loading = true;
	let disposed = false;
	let loadId = 0;
	let overviewVersion = 0;
	let scrollTimer: ReturnType<typeof setTimeout> | undefined;

	// In-app unsaved-changes guard (replaces native window.confirm).
	let leavePromptOpen = false;
	let pendingLeaveUrl: URL | null = null;
	let confirmedLeave = false;
	let pendingAreaHash: string | null = null;
	let pendingPanel = '';
	let acceptedHash = '#data';
	let archive: StorageGuard = { dirty: false, saving: false };
	let profile: ProfileGuard = { dirty: false, saving: false };
	setContext(STORAGE_GUARD, (state: StorageGuard) => { archive = state; });
	setContext(PROFILE_GUARD, (state: ProfileGuard) => { profile = state; });

	$: wizardIncomplete = settings != null && settings.setup_wizard_completed_at == null;

	function parseHash(hash: string): SettingsAreaId {
		// hash looks like "#area" or "#area/fieldId"; strip leading '#' and take
		// everything up to the first '/'.
		if (!hash || hash.length < 2) return 'home';
		const raw = hash.startsWith('#') ? hash.slice(1) : hash;
		// A field link lands in the field's own area, so links written before a
		// field moved (e.g. #trading/<an automation field>) still find it.
		const fieldId = parseHashField(hash);
		const owner = fieldId ? SETTINGS_MANIFEST.find((e) => e.id === fieldId) : undefined;
		if (owner) return owner.area;
		const areaPart = raw.split('/')[0];
		if (VALID_AREAS.has(areaPart)) return areaPart as SettingsAreaId;
		return 'home';
	}

	function parseHashField(hash: string): string | null {
		if (!hash || hash.length < 2) return null;
		const raw = hash.startsWith('#') ? hash.slice(1) : hash;
		const slash = raw.indexOf('/');
		return slash > 0 ? raw.slice(slash + 1) : null;
	}

	// "#area/fieldId" deep links (search picks, risk-page "Edit caps/limits") must
	// LAND on the field, not just switch the area. The area section renders after
	// the settings blob loads, so retry briefly until the element exists, then
	// scroll it into view and focus it (the focus ring marks the field).
	function scrollToHashField(): void {
		clearTimeout(scrollTimer);
		if (disposed || !settings || typeof window === 'undefined') return;
		const fieldId = parseHashField(window.location.hash);
		if (!fieldId) return;
		let attempts = 0;
		const tryScroll = () => {
			const el = document.getElementById(fieldId) ?? document.getElementById(`group-${fieldId}`);
			if (el) {
				if (el.matches('section[id^="group-"]')) {
					focusSettingsSection(el);
					return;
				}
				revealField(el);
				el.scrollIntoView({
					block: 'center',
					behavior: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
				});
				(el as HTMLElement).focus?.({ preventScroll: true });
			} else if (attempts++ < 30) {
				scrollTimer = setTimeout(tryScroll, 100);
			}
		};
		tryScroll();
	}

	// Open whatever folds a deep-linked field: an "Advanced" fold inside its
	// group, or a whole group that starts collapsed.
	function revealField(el: HTMLElement): void {
		for (let node = el.parentElement; node; node = node.parentElement) {
			if (node instanceof HTMLDetailsElement) node.open = true;
			if (node.hasAttribute('hidden')) {
				const toggle = node.parentElement?.querySelector<HTMLButtonElement>('header button[aria-expanded="false"]');
				toggle?.click();
				node.removeAttribute('hidden');
			}
		}
	}

	function allowArea(hash: string): boolean {
		const next = parseHash(hash);
		const leaving = [
			{ area: 'data', label: 'archive settings', ...archive },
			{ area: 'backtesting', label: 'Research settings', ...$researchGuard },
			{ area: 'ai', label: 'assistant profile', ...profile },
		].filter((panel) => next !== panel.area && (panel.dirty || panel.saving));
		if (!leaving.length) return true;
		if (!leaving.some((panel) => panel.saving)) {
			pendingAreaHash = hash;
			pendingPanel = leaving[0].label;
			pendingLeaveUrl = null;
			leavePromptOpen = true;
		}
		return false;
	}

	function handleHashChange(): void {
		const hash = window.location.hash;
		if (!allowArea(hash)) {
			// Search, history and direct fragment changes bypass the sidebar.
			if (hash !== acceptedHash) window.location.replace(acceptedHash);
			return;
		}
		acceptedHash = hash;
		showChanged = hash === '#changed';
		activeArea = parseHash(hash);
		scrollToHashField();
	}

	function setArea(id: string): void {
		if (!allowArea(`#${id}`)) return;
		if (id === 'changed') {
			showChanged = true;
			if (typeof window !== 'undefined') window.location.hash = '#changed';
			return;
		}
		showChanged = false;
		const nextArea = VALID_AREAS.has(id) ? (id as SettingsAreaId) : 'home';
		activeArea = nextArea;
		if (typeof window !== 'undefined' && window.location.hash !== `#${nextArea}`) {
			window.location.hash = `#${nextArea}`;
		}
	}

	async function loadSettings(): Promise<void> {
		const id = ++loadId;
		const initial = !settings;
		loadError = null;
		loading = initial;
		try {
			const result = await readSettings();
			if (disposed || id !== loadId) return;
			replaceOriginals(result);
			settings = result as unknown as Record<string, unknown>;
			overviewVersion++;
		} catch (error) {
			if (id === loadId) loadError = error instanceof Error ? error.message : 'Check the API connection.';
		} finally {
			if (id === loadId) loading = false;
		}
		if (!initial || id !== loadId) return;
		await tick();
		scrollToHashField();
	}

	onMount(() => {
		handleHashChange();
		window.addEventListener('hashchange', handleHashChange);
		return settingsRevision.subscribe(() => void loadSettings());
	});

	onDestroy(() => {
		disposed = true;
		clearTimeout(scrollTimer);
		if (typeof window !== 'undefined') {
			window.removeEventListener('hashchange', handleHashChange);
		}
	});

	// A reload or closed tab can't use the in-app prompt; ask the browser to warn.
	function handleBeforeUnload(event: BeforeUnloadEvent): void {
		if (!$researchGuard.dirty && !$researchGuard.saving && !archive.dirty && !archive.saving
			&& !profile.dirty && !profile.saving && get(dirtyFields).size === 0 && !get(savingSettings)) return;
		event.preventDefault();
		event.returnValue = '';
	}

	beforeNavigate((navigation) => {
		// Allow the navigation we re-triggered after the operator confirmed.
		if (confirmedLeave) {
			confirmedLeave = false;
			return;
		}
		// Full-page exits are handled by beforeunload. Staying on Settings keeps
		// the global draft and only checks the area-specific forms.
		if (navigation.willUnload) return;
		const next = navigation.to?.url;
		if (next?.pathname.replace(/\/$/, '') === '/settings') {
			if (!allowArea(next.hash)) navigation.cancel();
			return;
		}
		if (archive.saving || profile.saving || $researchGuard.saving || get(savingSettings)) {
			navigation.cancel();
			return;
		}
		if (!$researchGuard.dirty && !archive.dirty && !profile.dirty && get(dirtyFields).size === 0) return;
		// Cancel and surface a styled in-app prompt instead of a native dialog.
		navigation.cancel();
		pendingAreaHash = null;
		pendingLeaveUrl = navigation.to?.url ?? null;
		leavePromptOpen = true;
	});

	function cancelLeave(): void {
		pendingAreaHash = null;
		leavePromptOpen = false;
		pendingLeaveUrl = null;
	}

	function confirmLeave(): void {
		leavePromptOpen = false;
		if (pendingAreaHash !== null) {
			// Only the local panel unmounts. Keep unrelated global edits.
			const hash = pendingAreaHash;
			pendingAreaHash = null;
			archive = { dirty: false, saving: false };
			profile = { dirty: false, saving: false };
			researchGuard.set({ dirty: false, saving: false });
			acceptedHash = hash;
			activeArea = parseHash(hash);
			showChanged = hash === '#changed';
			window.location.hash = hash;
			return;
		}
		const url = pendingLeaveUrl;
		pendingLeaveUrl = null;
		// "Discard & leave" must actually discard: the save bar lives in the
		// global layout, so kept edits would follow the operator to other pages
		// where "Save all" would still commit them.
		clearDirty();
		// pendingLeaveUrl is null for full-page unloads / external nav; nothing to
		// re-trigger in that case, so just drop the guard.
		if (!url) return;
		confirmedLeave = true;
		void goto(url);
	}
</script>

<svelte:window on:beforeunload={handleBeforeUnload} />

<svelte:head><title>Settings | Forven</title></svelte:head>

<div class="work-page work-stack settings" data-testid="settings-page" class:pending={$dirtyFields.size > 0}>
	<header class="work-heading">
		<div class="work-actions">
			<h1>Settings</h1>
			{#if $dirtyFields.size}<span class="text-amber-300 text-xs">{$dirtyFields.size} pending</span>{/if}
		</div>
		{#if activeArea !== 'home' || showChanged}<div class="w-full max-w-md"><SettingsSearch /></div>{/if}
	</header>

	{#if wizardIncomplete}
		<div
			class="flex flex-wrap items-center justify-between gap-4 border border-yellow-900 bg-yellow-500/5 text-yellow-400 px-4 py-3"
			role="alert"
		>
			<span class="text-xs">Resume setup to choose your research pace or try a manual backtest.</span>
			<button
				type="button"
				on:click={openWizard}
				class="terminal-button text-[12px]"
			>
				Complete onboarding
			</button>
		</div>
	{/if}

	{#if loading}
		<p class="py-20 text-center font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Loading settings…</p>
	{:else if loadError && !settings}
		<div role="alert" class="space-y-3 border border-red-900 bg-red-500/5 px-4 py-3">
			<p class="text-sm text-red-400 [overflow-wrap:anywhere]">Could not load settings. {loadError}</p>
			<button class="terminal-button" type="button" on:click={loadSettings}>Retry settings</button>
		</div>
	{:else if settings}
		{#if loadError}
			<div class="flex flex-wrap items-center gap-2 text-sm text-amber-300" role="alert">
				<span>Saved values may be out of date. Check the connection and refresh before making more edits.</span>
				<button type="button" class="terminal-button" on:click={loadSettings}>Retry settings</button>
			</div>
		{/if}
		<div class="flex flex-col lg:flex-row gap-4 lg:gap-5">
			<SettingsSidebar active={showChanged ? 'changed' : activeArea} onChange={setArea} />
			<div class="flex-1 min-w-0">
				{#if showChanged}
					<ChangedSettingsView {settings} onOpenArea={setArea} />
				{:else}
				{#if areaMeta && activeArea !== 'home'}
					<div class="mb-4 flex flex-wrap items-baseline justify-between gap-2">
						<div>
							<h2 class="text-lg font-semibold text-sc-ink">{areaMeta.label}</h2>
							<p class="work-sub">{areaMeta.description}</p>
						</div>
						{#if areaMeta.deepLinks.length}
							<div class="flex gap-3">
								{#each areaMeta.deepLinks as link (link.href)}
									<a href={link.href} class="work-button">{link.label} →</a>
								{/each}
							</div>
						{/if}
					</div>
				{/if}
				{#if activeArea === 'home'}
					{#key overviewVersion}
						<SettingsHome {settings} />
					{/key}
				{:else}
					{#key activeArea}
						<SettingsAreaView area={activeArea} {settings} />
					{/key}
				{/if}
				{/if}
			</div>
		</div>
	{/if}

	{#if leavePromptOpen}
		<div
			class="fixed inset-0 z-50 flex items-center justify-center bg-sc-bg/80 p-4"
			role="dialog"
			aria-modal="true"
			aria-labelledby="settings-leave-title"
		>
			<div class="rounded-md w-full max-w-md border border-sc-line bg-sc-panel p-5 space-y-4">
				<h2 id="settings-leave-title" class="text-[14px] font-semibold text-sc-ink">
					Discard unsaved changes?
				</h2>
				<p class="text-xs text-sc-ink2">
					{#if pendingAreaHash !== null}
						Leaving this section will discard unsaved changes to your {pendingPanel}. Other settings edits will be kept.
					{:else}
						You have unsaved settings changes. Leaving this page will discard them.
					{/if}
				</p>
				<div class="flex justify-end gap-2">
					<button
						type="button"
						on:click={cancelLeave}
						class="terminal-button text-[12px]"
					>
						Stay on page
					</button>
					<button
						type="button"
						on:click={confirmLeave}
						class="terminal-button-danger text-[12px]"
					>
						Discard &amp; leave
					</button>
				</div>
			</div>
		</div>
	{/if}
</div>

<style>
	.settings.pending { padding-bottom: 11rem; }
	.settings :global(.terminal-card > header) { padding: 13px 16px; }
	.settings :global(.terminal-card > header h2) { flex-wrap: wrap; }
	.settings :global(.terminal-card > header h2 button) { text-align: left; flex-wrap: wrap; }
	.settings :global(.terminal-card label[title^="Setting ID"]) { color: #d4e3f9; font-size: 14px; }
	.settings :global(.terminal-card input), .settings :global(.terminal-card select) { max-width: 100%; }
	.settings :global(.terminal-card p.text-xs) { font-size: 13px; line-height: 1.5; }
</style>
