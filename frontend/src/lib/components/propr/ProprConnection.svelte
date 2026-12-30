<script lang="ts">
	import { onDestroy } from 'svelte';
	import {
		clearProprApiKey, getProprStatus, runProprConnectionTest, setProprApiKey,
		type ProprStatus
	} from '$lib/api/propr';
	import ConfirmDialog, { type ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';
	import { addToast } from '$lib/stores/toasts';

	export let status: ProprStatus;
	export let stale: boolean;
	export let refresh: () => void;
	export let mirrorEnabled: boolean;
	export let dirty = false;

	type Change = 'save' | 'remove';
	type Review = { action: Change; scope: string; mirror: boolean; spec: ConfirmDialogSpec };
	const labels = [
		['user', 'API key'], ['attempts', 'Challenges'], ['account', 'Account'], ['positions', 'Positions']
	] as const;
	const changed = 'Connection settings changed. Refresh and review the active key before trying again.';
	const uncertain = 'Key change unconfirmed. Check the active connection before trying again.';

	let draft = '';
	let draftScope = '';
	let review: Review | null = null;
	let busy: Change | 'test' | null = null;
	let message = '';
	let warning = false;
	let checks: { label: string; outcome: string }[] = [];
	let testedScope = '';
	let destroyed = false;

	function scopeOf(s: ProprStatus): string {
		return JSON.stringify([s.enabled, s.api_key_configured, s.environment_key, s.credential_revision, s.base_url]);
	}

	$: dirty = !!draft.trim();
	$: scope = scopeOf(status);
	$: connection = JSON.stringify([scope, status.account_id, status.attempt_id, status.user_id]);
	$: configured = status.api_key_configured === true;
	$: environment = status.environment_key === true;
	$: editable = status.enabled && status.environment_key === false && typeof status.credential_revision === 'string'
		&& typeof status.api_key_configured === 'boolean' && !stale;
	$: conflict = !!draft && draftScope !== scope;
	$: verified = !stale && configured && status.connected === true && !!status.account_id
		&& !status.account_error && !status.connection_error;
	$: if (review && (!editable || review.scope !== scope || review.mirror !== mirrorEnabled)) {
		review = null;
		warning = true;
		message = changed;
	}
	$: if (testedScope && (testedScope !== connection || stale)) {
		checks = [];
		testedScope = '';
		message = '';
	}

	// The page keeps this instance mounted across tabs. Drafts never enter a store,
	// URL, saved page state or notification.
	onDestroy(() => { destroyed = true; draft = ''; });

	function edit(value: string) {
		if (!draft) draftScope = scope;
		draft = value;
		message = '';
		checks = [];
		testedScope = '';
	}

	function request(action: Change) {
		if (busy || !editable || conflict || (action === 'save' ? !draft.trim() : !configured || !!draft)) return;
		if (!configured && !mirrorEnabled) {
			void submit(action, scope, false);
			return;
		}
		const remove = action === 'remove';
		review = {
			action, scope, mirror: mirrorEnabled,
			spec: {
				title: remove ? 'Remove the saved key?' : configured ? 'Replace the saved key?' : 'Connect with the mirror on?',
				warn: remove
					? 'Positions and orders stay open. Manage them directly at Propr until you reconnect.'
					: 'A different key can switch accounts. Check open positions and orders on the previous account first.',
				rows: [['Strategy mirror', mirrorEnabled ? 'On' : 'Off']],
				cta: remove ? 'Remove key' : configured ? 'Replace key' : 'Connect account',
				danger: true
			}
		};
	}

	async function submit(action: Change, expected: string, mirror: boolean) {
		if (busy || !editable || conflict || scope !== expected || mirror !== mirrorEnabled) return;
		const saving = action === 'save';
		busy = action;
		message = '';
		checks = [];
		testedScope = '';
		warning = true;
		let sent = false;
		try {
			// Another tab can replace or clear the credential while a confirmation is open.
			const before = await getProprStatus(false);
			if (destroyed || stale || scopeOf(status) !== expected || scopeOf(before) !== expected || mirror !== mirrorEnabled) {
				message = changed;
				return;
			}
			sent = true;
			if (saving) {
				const receipt = await setProprApiKey(draft.trim(), before.credential_revision);
				if (receipt?.ok !== true || receipt.status?.enabled !== true || receipt.status.api_key_configured !== true) throw new Error();
			} else if ((await clearProprApiKey(before.credential_revision))?.ok !== true) throw new Error();
			const after = await getProprStatus(false);
			if (after.environment_key === true) {
				message = 'The server environment controls the active key. Check it before relying on this change.';
			} else if (after.enabled === true && after.environment_key === false && after.api_key_configured === saving
				&& after.base_url === before.base_url && after.credential_revision && after.credential_revision !== before.credential_revision) {
				warning = false;
				message = saving ? 'Propr key saved. Test the connection to verify access.' : 'Saved Propr key removed.';
			} else message = uncertain;
		} catch (error) {
			message = (error as { status?: number })?.status === 409
				? 'The key changed or a mirror run is in progress. Refresh before editing the connection.'
				: sent ? uncertain : 'Could not verify the current settings. Refresh before changing the key.';
		} finally {
			review = null;
			if (sent) {
				draft = '';
				// Reloading discards the prior account and may unmount this panel.
				addToast(message, warning ? 'warning' : 'success');
				try { await refresh(); }
				catch { warning = true; message += ' Refresh the page for the latest status.'; }
			}
			busy = null;
		}
	}

	async function test() {
		if (busy || !configured || stale || !status.enabled) return;
		const expected = connection;
		busy = 'test';
		warning = true;
		message = '';
		checks = [];
		try {
			const reply = await runProprConnectionTest();
			const latest = await getProprStatus(false);
			if (destroyed || stale || expected !== connection || scopeOf(latest) !== scope) {
				message = changed;
				return;
			}
			// Never render names, details or error text supplied by the remote service.
			testedScope = expected;
			checks = labels.map(([name, label]) => {
				const rows = Array.isArray(reply?.checks) ? reply.checks.filter(row => row?.name === name) : [];
				const ok = rows.length === 1 ? rows[0].ok : undefined;
				return { label, outcome: ok === true ? 'Passed' : ok === false ? 'Failed' : 'Unverified' };
			});
			warning = reply?.ok !== true || reply.checks?.length !== labels.length || checks.some(row => row.outcome !== 'Passed');
			message = warning ? 'Connection incomplete. Check the active key and challenge, then retry.' : 'All four connection checks passed.';
		} catch {
			message = 'Connection test unavailable. Check your network and retry.';
		} finally {
			busy = null;
		}
	}
</script>

{#if status.enabled}
	<div class="grid min-w-0 gap-4 text-[13px] leading-5 text-sc-ink2 [overflow-wrap:anywhere] lg:grid-cols-2">
		<section class="terminal-card min-w-0 space-y-3 p-3 sm:p-4" aria-labelledby="propr-key-heading">
			<header class="flex flex-wrap items-center justify-between gap-2">
				<h2 class="text-sm font-semibold text-sc-ink" id="propr-key-heading">Propr API key</h2>
				<span class="rounded border border-sc-line2 bg-sc-panel2 px-2 text-xs text-sc-ink2">
					{stale ? 'Status out of date' : environment ? 'Server environment' : !editable ? 'Source unknown' : configured ? 'Saved locally' : 'No key'}
				</span>
			</header>
			{#if environment}
				<p>A server environment key takes priority over any saved key. Change it on the server and restart Forven to switch accounts.</p>
			{:else if !editable}
				<p>Refresh to verify which key is active. If the source stays unknown, update and restart the Forven backend.</p>
			{:else}
				<p>Copy your key from Settings at Propr. Forven encrypts it on this installation.</p>
				<label class="grid min-w-0 gap-1 text-xs text-sc-ink2">
					{configured ? 'Replacement API key' : 'API key'}
					<input class="terminal-input min-w-0" type="password" autocomplete="off" autocapitalize="off" spellcheck="false"
						value={draft} on:input={(event) => edit(event.currentTarget.value)} disabled={!!busy || !!review}
						placeholder={configured ? 'Paste a new key to replace the saved one' : 'Paste your Propr API key'} />
				</label>
				{#if conflict}<p role="alert">The active key changed while you were editing. Discard the draft and review the connection.</p>{/if}
				<div class="flex flex-wrap gap-2">
					<button type="button" class="terminal-button-primary" disabled={!!busy || !draft.trim() || conflict} on:click={() => request('save')}>
						{busy === 'save' ? 'Saving…' : configured ? 'Replace key' : 'Save key'}
					</button>
					{#if draft}
						<button type="button" class="terminal-button" disabled={!!busy} on:click={() => edit('')}>Discard draft</button>
					{:else if configured}
						<button type="button" class="terminal-button-danger" disabled={!!busy} on:click={() => request('remove')}>Remove key</button>
					{/if}
				</div>
			{/if}
			{#if draft && !editable}
				<button type="button" class="terminal-button" disabled={!!busy} on:click={() => edit('')}>Discard draft</button>
			{/if}
			{#if mirrorEnabled}
				<p class="rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs">The mirror is on. A key for a different challenge pauses it. Check any open orders on the original account before switching.</p>
			{/if}
			{#if configured}
				<div class="flex flex-wrap items-center gap-2 border-t border-sc-line pt-3">
					<button type="button" class="terminal-button" disabled={!!busy || stale} on:click={test}>
						{busy === 'test' ? 'Testing…' : 'Test connection'}
					</button>
					<span class="text-xs text-sc-ink3">Reads the active account only. No orders are placed.</span>
				</div>
			{/if}
			{#if message}<p role={warning ? 'alert' : 'status'}>{message}</p>{/if}
			{#if checks.length}
				<ul class="grid gap-1 rounded-md bg-sc-panel2 px-3 py-2 text-xs" aria-label="Connection checks">
					{#each checks as check}
						<li class="flex items-center justify-between gap-2">
							<span>{check.label}</span>
							<span class={check.outcome === 'Passed' ? 'text-emerald-500' : 'font-medium text-sc-ink'}>{check.outcome}</span>
						</li>
					{/each}
				</ul>
			{/if}
		</section>
		<section class="terminal-card min-w-0 space-y-3 p-3 sm:p-4" aria-labelledby="propr-permissions-heading">
			<h2 class="text-sm font-semibold text-sc-ink" id="propr-permissions-heading">Account permissions</h2>
			{#if !verified}
				<p>{stale ? 'Refresh to check current permissions.' : configured ? 'Verify your connection and active challenge before relying on these permissions.' : 'Connect an account to check its permissions.'}</p>
			{/if}
			{#each [
				{ label: 'New positions', value: status.orders_allowed, detail: 'Real accounts require the server’s live trading opt-in. Without it, Forven must verify a paper account before each entry. Risk limits still apply.' },
				{ label: 'Exits and cancellations', value: status.closes_allowed, detail: 'Closing positions, adding protective orders and cancelling orders use separate permission. They do not require the live trading opt-in.' }
			] as permission}
				<div class="space-y-1 border-t border-sc-line pt-3">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<h3 class="font-medium text-sc-ink">{permission.label}</h3>
						<span class="rounded bg-sc-panel2 px-2 text-xs text-sc-ink">
							{!verified || typeof permission.value !== 'boolean' ? 'Unverified' : permission.value ? 'Allowed' : 'Blocked'}
						</span>
					</div>
					{#if verified && !permission.value && (permission.label === 'New positions' ? status.entry_block : status.exit_block)}
						<p class="text-xs text-amber-400">{permission.label === 'New positions' ? status.entry_block : status.exit_block}</p>
					{/if}
					<p class="text-xs leading-5 text-sc-ink2">{permission.detail}</p>
				</div>
			{/each}
		</section>
	</div>
	{#if review}
		<ConfirmDialog spec={review.spec} busy={!!busy}
			on:cancel={() => review = null} on:confirm={() => review && submit(review.action, review.scope, review.mirror)}>
			{#if review.mirror}<p class="text-xs text-sc-ink2">{review.action === 'remove'
				? 'The mirror will lose access to this account.' : 'The mirror may send trades using the new key.'}</p>{/if}
		</ConfirmDialog>
	{/if}
{/if}
