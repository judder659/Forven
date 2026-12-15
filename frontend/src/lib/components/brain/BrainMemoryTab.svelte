<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { dialogFocus } from '$lib/utils/dialogFocus';
	import { beforeNavigate } from '$app/navigation';
	import {
		getBrainMemory,
		getBrainMemoryHistory,
		putBrainMemory,
		type BrainMemoryHistoryRow,
		type BrainMemoryState
	} from '$lib/api/brain';

	let state: BrainMemoryState | null = null;
	let history: BrainMemoryHistoryRow[] = [];
	let loading = true;
	let error = '';
	let saveError = '';
	let toast = '';
	let toastTimer: ReturnType<typeof setTimeout> | null = null;
	let realtime: RealtimeRefreshController | null = null;

	let editing = false;
	let draft = '';
	let saving = false;
	let originalBody = '';
	let originalRevision: string | undefined;
	let historyError = false;
	let requestRevision = 0;
	let disposed = false;

	$: dirty = editing && draft !== originalBody;
	$: conflict = editing && state != null && (state.revision !== originalRevision || state.body !== originalBody);
	beforeNavigate((navigation) => {
		if (!dirty && !saving) return;
		if (navigation.willUnload || saving || !confirm('Discard your unsaved working notes and leave?')) navigation.cancel();
	});

	// In-page confirm dialog (replaces window.confirm so the prompt is themed
	// and testable rather than a native browser modal).
	let confirmMessage = '';
	let confirmResolve: ((ok: boolean) => void) | null = null;

	function askConfirm(message: string): Promise<boolean> {
		confirmMessage = message;
		return new Promise<boolean>((resolve) => {
			confirmResolve = resolve;
		});
	}

	function resolveConfirm(ok: boolean) {
		const resolve = confirmResolve;
		confirmResolve = null;
		confirmMessage = '';
		if (resolve) resolve(ok);
	}

	$: charCount = Array.from(draft).length;
	$: cap = state?.cap ?? 2000;
	$: pct = cap === 0 ? 0 : Math.min(100, (charCount / cap) * 100);
	$: overCap = charCount > cap;
	$: barClass =
		pct >= 80
			? 'bg-[#e5574f]'
			: pct >= 60
				? 'bg-[#e7b24a]'
				: 'bg-[#3cc48f]';

	const PRIMARY =
		'rounded-md bg-sc-ink px-3 py-1.5 text-[12px] font-medium text-sc-bg hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40';
	const BUTTON =
		'rounded-md border border-sc-line2 px-3 py-1.5 text-[12px] text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink disabled:cursor-not-allowed disabled:opacity-50';
	const BADGE = 'rounded border px-1.5 py-px font-plex-cond text-[10.5px] font-medium uppercase tracking-[0.06em]';
	const EXCERPT = 'min-w-0 rounded border border-sc-line bg-sc-bg p-1.5';
	const EXCERPT_LABEL = 'mb-1 block font-plex-cond text-[10.5px] uppercase tracking-[0.08em] text-sc-ink3';
	const EXCERPT_PRE = 'm-0 whitespace-pre-wrap break-words font-plex-mono text-[11.5px] text-sc-ink';

	function mutationClass(type: string | null | undefined): string {
		if (type === 'add') return `${BADGE} border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]`;
		if (type === 'remove') return `${BADGE} border-[#e5574f]/40 bg-[#e5574f]/10 text-[#f2956f]`;
		return `${BADGE} border-sc-line2 bg-sc-raise text-sc-ink2`;
	}

	function showToast(message: string) {
		toast = message;
		if (toastTimer) clearTimeout(toastTimer);
		toastTimer = setTimeout(() => {
			toast = '';
		}, 5000);
	}

	async function refresh(silent = false) {
		if (silent && saving) return;
		const request = ++requestRevision;
		try {
			const [notes, changes] = await Promise.allSettled([getBrainMemory(), getBrainMemoryHistory(20)]);
			if (request !== requestRevision || disposed) return;
			historyError = changes.status === 'rejected';
			if (changes.status === 'fulfilled') history = changes.value.history;
			if (notes.status === 'rejected') throw notes.reason;
			state = notes.value;
			error = '';
		} catch (e) {
			if (request === requestRevision) error = e instanceof Error ? e.message : 'Check the connection and retry.';
		} finally {
			if (request === requestRevision) loading = false;
		}
	}

	function reviewLatest() {
		originalBody = state?.body ?? '';
		originalRevision = state?.revision;
		saveError = '';
	}

	function startEdit() {
		reviewLatest();
		draft = originalBody;
		editing = true;
	}

	function cancelEdit() {
		if (dirty && !confirm('Discard your unsaved working notes?')) return;
		editing = false;
		draft = '';
		saveError = '';
	}

	function canRestore(value: string | null): value is string {
		// A prefix at the excerpt cap or a window around a deep edit can be incomplete.
		return value != null && Array.from(value).length < 200 && !value.startsWith('…') && !value.endsWith('…');
	}

	async function save() {
		if (overCap || saving || confirmResolve || conflict || error || !state) return;
		const body = draft;
		if (body === state.body) {
			editing = false;
			showToast('No changes to save.');
			return;
		}
		await commit(body, `Replace the current working notes with your draft? (${charCount} of ${cap} characters)`, 'Working notes saved.');
	}

	async function commit(body: string, prompt: string, success: string) {
		if (!state || error || saving || confirmResolve || conflict || disposed) return;
		const revision = state.revision;
		const previous = state.body;
		const fromDraft = editing;
		const confirmed = await askConfirm(prompt);
		if (!confirmed || error || disposed || fromDraft !== editing || (fromDraft && body !== draft)) return;
		if (revision !== state?.revision || previous !== state?.body) {
			saveError = 'The notes changed during confirmation. Review the current version and try again.';
			return;
		}
		++requestRevision;
		saving = true;
		saveError = '';
		try {
			const next = await putBrainMemory(body, { expectedRevision: revision });
			if (disposed) return;
			state = next;
			editing = false;
			draft = '';
			showToast(success);
			await refresh();
		} catch (e) {
			const msg = e instanceof Error ? e.message : String(e);
			saveError = msg.includes('memory_cap_exceeded') ? `Shorten the draft to ${cap} characters before saving.` : `Could not save. ${msg}`;
			if (!disposed) await refresh();
		} finally {
			saving = false;
		}
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	onMount(() => {
		void refresh(false);
		realtime = createRealtimeRefresh(() => refresh(true), {
			seeded: true, fallbackMs: 30000, wsDebounceMs: 1500, pollWhenWsOfflineOnly: false
		});
		realtime.start();
	});

	onDestroy(() => {
		disposed = true;
		requestRevision++;
		realtime?.stop();
		if (toastTimer) clearTimeout(toastTimer);
		// Reject any in-flight confirm so a pending save() promise can settle.
		if (confirmResolve) resolveConfirm(false);
	});
</script>

<div class="flex flex-col gap-4 [overflow-wrap:anywhere]">
	<p class="m-0 rounded-md border border-sc-line bg-sc-panel px-3 py-2 text-xs leading-relaxed text-sc-ink2">
		Working Notes carry the current focus and blockers into each Brain cycle. Manage longer-term memory in
		<a href="/agents" class="underline">Agents</a>. History stores short excerpts. Only complete notes can be restored.
	</p>
	{#if saveError && !editing}<p role="alert" class="text-sm text-red-400">{saveError}</p>{/if}
	{#if loading}
		<div class="text-[13px] text-sc-ink3">Loading memory…</div>
	{/if}
	{#if error}
		<div class="rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f2956f]" role="alert">
			<strong class="font-medium">{state ? 'Working notes may be out of date.' : 'Could not load working notes.'}</strong>
			{error}
			<button class="ml-2 underline transition-colors hover:text-sc-ink" type="button" on:click={() => refresh(false)}>retry</button>
		</div>
	{/if}
	{#if state}
		{#if historyError}
			<div class="text-xs text-[#e7b24a]" role="status">
				Change history is unavailable. <button type="button" class="underline" on:click={() => void refresh()}>Retry history</button>
			</div>
		{/if}
		<div class="flex flex-wrap gap-x-6 gap-y-1 text-[12.5px] text-sc-ink2">
			<span>Updated by <strong class="font-medium text-sc-ink">{state.updated_by ?? '—'}</strong></span>
			<span>at {formatTimestamp(state.updated_at)}</span>
			<span class="font-plex-mono text-[12px]">{state.char_count} / {state.cap} chars</span>
		</div>

		{#if editing}
			{#if conflict}
				<section class="grid gap-2 rounded-md border border-[#e7b24a]/40 p-3 text-[13px]" role="alert">
					<p class="m-0 text-[#e7b24a]">Working notes changed while you were editing. Review the latest version below and merge any changes into your draft.</p>
					<pre class={EXCERPT_PRE}>{state.body || 'The notes were cleared.'}</pre>
					<button type="button" class={BUTTON} on:click={reviewLatest}>I reviewed the latest notes</button>
				</section>
			{/if}
			<div class="flex flex-col gap-2 rounded-md border border-sc-line bg-sc-panel p-3.5">
				<textarea
					class="w-full resize-y rounded-md border border-sc-line2 bg-sc-bg p-3 font-plex-mono text-[13px] text-sc-ink outline-none placeholder:text-sc-ink4 focus:border-sc-ink4 disabled:opacity-60"
					bind:value={draft}
					rows="14"
					aria-label="Working notes draft"
					placeholder="Brain operational notes…"
					disabled={saving}
				></textarea>
				<div class="flex items-center gap-3">
					<div class="h-1.5 flex-1 overflow-hidden rounded-full bg-sc-raise">
						<div class="h-full transition-[width] duration-100 {barClass}" style="width: {Math.min(100, pct)}%"></div>
					</div>
					<span
						class="min-w-[80px] text-right font-plex-mono text-[12px] {overCap ? 'font-semibold text-[#f2956f]' : 'text-sc-ink2'}"
					>
						{charCount} / {cap}
					</span>
				</div>
				{#if saveError}
					<div class="rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-1.5 text-[12.5px] text-[#f2956f]" role="alert">{saveError}</div>
				{/if}
				<div class="mt-1 flex flex-wrap gap-2">
					<button
						type="button"
						class={PRIMARY}
						on:click={save}
						disabled={saving || overCap || conflict || Boolean(error)}
					>
						{saving ? 'Saving…' : 'Save'}
					</button>
					<button type="button" class={BUTTON} on:click={cancelEdit} disabled={saving}>Cancel</button>
				</div>
			</div>
		{:else}
			<div class="flex flex-col gap-2">
				{#if state.body}
					<pre class="m-0 whitespace-pre-wrap break-words rounded-md border border-sc-line bg-sc-panel p-3.5 font-plex-mono text-[13px] leading-relaxed text-sc-ink">{state.body}</pre>
				{:else}
					<p class="m-0 text-[13px] text-sc-ink3">Brain memory is empty.</p>
				{/if}
				<div class="mt-1 flex flex-wrap gap-2">
					<button type="button" class={PRIMARY} on:click={startEdit} disabled={saving || !!error}>Edit</button>
					{#if state.body}
						<button type="button" class="terminal-button-danger" disabled={saving || !!error || !state.revision}
							on:click={() => commit('', 'Clear all working notes? Only a short excerpt may remain in the history.', 'Working notes cleared.')}>Clear notes</button>
					{/if}
					<button type="button" class={BUTTON} on:click={() => refresh(false)}>Refresh</button>
				</div>
			</div>
		{/if}

		<section>
			<h2 class="m-0 mb-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Recent changes</h2>
			{#if history.length === 0 && !historyError}
				<p class="m-0 text-[13px] text-sc-ink3">No changes recorded yet.</p>
			{:else}
				<ul class="m-0 flex list-none flex-col gap-2 p-0">
					{#each history as row (row.id)}
						<li class="rounded-md border border-sc-line bg-sc-panel px-3 py-2.5">
							<div class="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-sc-ink2">
								<span class={mutationClass(row.mutation_type)}>
									{row.mutation_type}
								</span>
								<span class="text-sc-ink">{row.mutated_by ?? '—'}</span>
								<span class="text-sc-ink3">{formatTimestamp(row.mutated_at)}</span>
								{#if !editing && canRestore(row.before_excerpt) && row.before_excerpt !== state.body}
									<button type="button" class="ml-auto underline" disabled={saving || historyError || !!error || !state.revision}
										on:click={() => commit(row.before_excerpt ?? '', `Restore the previous notes from change #${row.id}? This replaces the current notes.`, 'Working notes restored.')}>Revert to before</button>
								{/if}
							</div>
							<div class="grid grid-cols-1 gap-2 md:grid-cols-2">
								<div class={EXCERPT}>
									<span class={EXCERPT_LABEL}>before</span>
									<pre class={EXCERPT_PRE}>{row.before_excerpt ?? ''}</pre>
								</div>
								<div class={EXCERPT}>
									<span class={EXCERPT_LABEL}>after</span>
									<pre class={EXCERPT_PRE}>{row.after_excerpt ?? ''}</pre>
								</div>
							</div>
						</li>
					{/each}
				</ul>
			{/if}
		</section>
	{/if}

	{#if confirmMessage}
		<button
			type="button"
			class="fixed inset-0 z-[1001] cursor-pointer border-0 bg-black/70 p-0"
			aria-label="Cancel"
			on:click={() => resolveConfirm(false)}
		></button>
		<div
			class="fixed left-1/2 top-1/2 z-[1002] w-[calc(100%-2rem)] max-w-[420px] -translate-x-1/2 -translate-y-1/2 rounded-md border border-sc-line2 bg-sc-panel p-5 shadow-2xl"
			use:dialogFocus
			role="dialog"
			aria-modal="true"
			aria-label="Confirm"
			tabindex="-1"
		>
			<p class="m-0 mb-4 text-[14px] leading-normal text-sc-ink">{confirmMessage}</p>
			<div class="flex justify-end gap-2">
				<button type="button" class={PRIMARY} on:click={() => resolveConfirm(true)}>
					Confirm
				</button>
				<button type="button" class={BUTTON} on:click={() => resolveConfirm(false)}>Cancel</button>
			</div>
		</div>
	{/if}

	{#if toast}
		<div class="fixed bottom-4 left-4 right-4 z-[1000] rounded-md border border-sc-line2 bg-sc-panel px-4 py-3 text-[13px] text-sc-ink shadow-2xl sm:bottom-6 sm:left-auto sm:right-6 sm:max-w-[380px]" role="status">{toast}</div>
	{/if}
</div>
