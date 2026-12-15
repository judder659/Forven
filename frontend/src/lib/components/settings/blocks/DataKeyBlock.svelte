<script lang="ts">
	import { deleteApiKey, testApiKey } from '$lib/api/forven';
	import ConfirmDialog from '$lib/components/ConfirmDialog.svelte';
	import { dirtyFields, savingSettings } from '$lib/settings/dirty';
	import { refreshSettings } from '$lib/settings/read';

	export let settings: Record<string, unknown>;

	let busy: 'check' | 'remove' | null = null;
	let confirmRemove = false;
	let feedback = '';
	let failure = false;
	$: pending = $dirtyFields.has('api-keys.polygon') || $savingSettings;
	$: unavailable = settings.polygon_keys_unavailable === true;
	$: configured = settings.polygon_has_key === true;
	$: override = settings.polygon_env_override === true;
	$: checked = typeof settings.polygon_last_tested === 'string' ? Date.parse(settings.polygon_last_tested) : NaN;
	$: last = settings.polygon_test_status === 'success' ? 'Accepted'
		: settings.polygon_test_status === 'failed' ? 'Access denied'
		: settings.polygon_test_status === 'unavailable' ? 'Check unavailable' : '';
	$: if (pending) {
		feedback = '';
		confirmRemove = false;
	}

	async function act(action: 'check' | 'remove'): Promise<void> {
		if (busy || pending || !configured || unavailable) return;
		busy = action;
		feedback = '';
		try {
			if (action === 'check') {
				const result = await testApiKey('polygon');
				feedback = result.message;
				failure = result.test_status !== 'success';
			} else {
				await deleteApiKey('polygon');
				feedback = 'Saved key removed.';
				failure = false;
			}
			refreshSettings();
		} catch {
			failure = true;
			feedback = 'Could not confirm the result. Refresh Settings and retry.';
		} finally {
			busy = null;
			confirmRemove = false;
		}
	}
</script>

<div class="mb-2 grid gap-2 text-xs text-sc-ink2">
	{#if override}
		<p>POLYGON_API_KEY is set on the server. Downloads use that key. These controls affect only the saved key.</p>
	{/if}
	{#if unavailable}
		<p role="alert">Forven cannot read the saved key. Restore the matching encryption key and database, then refresh Settings.</p>
	{:else if configured}
		<div class="flex flex-wrap items-center gap-2">
			<button type="button" class="terminal-button" disabled={pending || !!busy} on:click={() => act('check')}>
				{busy === 'check' ? 'Testing…' : 'Test saved key'}
			</button>
			<button type="button" class="terminal-button" disabled={pending || !!busy} on:click={() => confirmRemove = true}>
				Remove saved key
			</button>
			{#if pending}
				<span>Save or discard edits before testing.</span>
			{:else if last && Number.isFinite(checked)}
				<span>{last} · {new Date(checked).toLocaleString()}</span>
			{:else}
				<span>Saved key has not been tested.</span>
			{/if}
		</div>
	{:else}
		<p>Optional for Polygon data. You can run a backtest with the included data without a key.</p>
	{/if}
	{#if feedback && !pending}
		<p role="status" class={failure ? 'text-amber-300' : 'text-emerald-400'}>{feedback}</p>
	{/if}
</div>

{#if confirmRemove}
	<ConfirmDialog
		spec={{
			title: 'Remove the saved Polygon key?',
			warn: override
				? 'This removes the saved copy. The server environment key will still be used.'
				: 'Future Polygon downloads may need a new key. Downloaded data stays on this device.',
			cta: 'Remove key', danger: true,
		}}
		busy={busy === 'remove'}
		on:cancel={() => confirmRemove = false}
		on:confirm={() => act('remove')}
	/>
{/if}
