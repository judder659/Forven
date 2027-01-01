<script lang="ts">
	import {
		dirtyFields,
		researchGuard,
		originalValues,
		pendingValues,
		savingSettings,
		walletSettingsWrites,
		acceptSavedSection,
		clearDirty,
		groupDirtyByBackendSection,
		listEmptyNumericDirtyFields,
	} from '$lib/settings/dirty';
	import { updateSettingsSection } from '$lib/api';
	import { SETTINGS_MANIFEST } from '$lib/settings/manifest';
	import { refreshSettings } from '$lib/settings/read';
	import { addToast } from '$lib/stores/processTracker';
	import ConfirmDialog, { type ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';
	import { REAL_MONEY_PHRASE, changeSummary, realMoneyWarnings } from '$lib/settings/realMoney';

	export let currentValues: Record<string, unknown>;

	let error: string | null = null;
	let confirmSpec: ConfirmDialogSpec | null = null;
	let reviewed: string | null = null;

	$: count = $dirtyFields.size;
	$: saving = $savingSettings;
	$: hidden = count === 0 && !saving;

	function changes(): Record<string, unknown> {
		const values = { ...currentValues, ...$pendingValues };
		return Object.fromEntries([...$dirtyFields].map((id) => [id, values[id]]));
	}

	function reviewKey(): string {
		const snapshot = changes();
		return JSON.stringify(Object.keys(snapshot).sort().map((id) => [id, $originalValues[id], snapshot[id]]));
	}

	async function saveAll() {
		if ($researchGuard.saving || $savingSettings || !$dirtyFields.size) return;
		error = null;
		const snapshot = changes();
		// Refuse to submit empty numeric fields — a persisted null silently
		// poisons backend configs. Mirror of the backend's 400 on null leaves.
		const emptyNumeric = listEmptyNumericDirtyFields(snapshot);
		if (emptyNumeric.length > 0) {
			error = `${emptyNumeric.map((f) => `'${f.label}'`).join(', ')} ${
				emptyNumeric.length === 1 ? 'is' : 'are'
			} empty — enter a number or revert`;
			return;
		}
		const grouped = groupDirtyByBackendSection(snapshot);
		if (Object.keys(grouped).length === 0) {
			error = 'No saveable fields';
			return;
		}
		// Each section is its own transaction. Apply limits first and stop on
		// the first refusal, before a later switch can expose real funds.
		const sensitive = new Set(SETTINGS_MANIFEST.filter((entry) =>
			entry.id in snapshot && realMoneyWarnings([entry.id], snapshot).length > 0
		).map((entry) => entry.backendSection));
		const sections = Object.entries(grouped).sort(([a], [b]) => Number(sensitive.has(a)) - Number(sensitive.has(b)));
		const changesWallet = 'hyperliquid' in grouped || ['live_books_enabled', 'hyperliquid_long_book_address',
			'hyperliquid_short_book_address'].some((key) => key in (grouped.risk ?? {}));
		let written = 0;
		$savingSettings = true;
		if (changesWallet) walletSettingsWrites.update((count) => count + 1);
		try {
			for (const [section, payload] of sections) {
				try {
					const result = await updateSettingsSection(section, payload);
					const stamp = section === 'pipeline' ? result?.created_at : result?.updated_at;
					const stamped = result?.status === undefined && typeof stamp === 'string' && Number.isFinite(Date.parse(stamp));
					if (result?.status !== 'ok' && !stamped) {
						throw new Error('The server did not confirm the settings write.');
					}
				} catch (reason) {
					const message = reason instanceof Error ? reason.message : String(reason);
					error = `${written ? 'Some settings were saved. ' : ''}Could not save ${section}. ${message} Review the remaining changes and retry.`;
					addToast(error, 'error', undefined, 12_000);
					return;
				}
				acceptSavedSection(section, snapshot);
				written++;
			}
			addToast($dirtyFields.size ? 'Saved. Newer edits are still pending.' : 'Settings saved', 'success');
		} finally {
			$savingSettings = false;
			if (written) refreshSettings();
			if (changesWallet) walletSettingsWrites.update((count) => count - 1);
		}
	}

	// Real-money switches (live mode, testnet off, automatic go-live) never save
	// on a bare click: the operator sees every pending change and types LIVE.
	function requestSave() {
		const snapshot = changes();
		const warnings = realMoneyWarnings($dirtyFields, snapshot);
		if (warnings.length === 0) {
			void saveAll();
			return;
		}
		reviewed = reviewKey();
		confirmSpec = {
			title: 'Save changes that affect real money?',
			warn: warnings.join(' '),
			rows: changeSummary($dirtyFields, $originalValues, snapshot),
			cta: 'Save changes',
			danger: true,
			phrase: REAL_MONEY_PHRASE,
		};
	}

	function cancelReview(): void {
		confirmSpec = null;
		reviewed = null;
	}

	async function confirmSave() {
		const matches = reviewed === reviewKey();
		cancelReview();
		if (!matches) {
			error = 'The draft changed. Review it and select Save all again.';
			return;
		}
		await saveAll();
	}

	function revertAll() {
		clearDirty();
	}
</script>

{#if !hidden}
	<div
		style:right="var(--helper-space, 0px)"
		class="fixed bottom-0 left-0 z-40 bg-sc-panel border-t border-sc-line py-3 px-3 sm:px-6 flex flex-wrap items-center justify-between gap-2 max-h-[45dvh] overflow-auto"
	>
		<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-yellow-400"
			>{count} unsaved change{count === 1 ? '' : 's'}
			{#if $researchGuard.dirty} · Excludes the Research panel. Save it separately.{/if}</span
		>
		<div class="flex min-w-0 flex-wrap items-center gap-2">
			{#if error}<span role="alert" class="text-xs text-red-400 [overflow-wrap:anywhere]">{error}</span>{/if}
			<button
				type="button"
				on:click={revertAll}
				disabled={saving || $researchGuard.saving}
				class="terminal-button text-[12px]"
			>
				Revert all
			</button>
			<button
				type="button"
				on:click={requestSave}
				disabled={saving || $researchGuard.saving}
				class="terminal-button-primary text-[12px]"
			>
				{saving ? 'Saving…' : 'Save all'}
			</button>
		</div>
	</div>
{/if}

{#if confirmSpec}
	<ConfirmDialog spec={confirmSpec} busy={saving} on:cancel={cancelReview} on:confirm={confirmSave} />
{/if}
