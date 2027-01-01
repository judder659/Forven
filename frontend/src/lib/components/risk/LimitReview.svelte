<script lang="ts">
	import { onDestroy, onMount, tick } from 'svelte';
	import { rebaselineEquityAnchors, setLiveNotionalCeiling } from '$lib/api/forven';
	import { triggerHeartbeat } from '$lib/stores/heartbeat';
	import { readPositionCap } from '$lib/stores/operatorReview';
	import { exchangeLabel, formatUsd } from '$lib/utils/liveDashboard';

	export let accountScope: string;
	export let network: 'mainnet' | 'testnet' | null;
	export let valid: boolean;
	export let expiresAt: number;
	export let change: { kind: 'equity' } | { kind: 'cap' | 'clear'; strategy: string; current?: number; slice?: number };
	export let dismiss: () => void;
	export let refresh: () => void;

	let dialog: HTMLDialogElement;
	let back: HTMLButtonElement;
	let editing = change.kind === 'cap';
	let input = change.kind === 'cap' && change.current ? String(change.current) : '';
	let busy = false;
	let feedback = '';
	let complete = false;
	let timer: ReturnType<typeof setTimeout> | undefined;
	const expired = 'Account or risk data changed or expired. Check the latest readings and review the change again.';
	// A later recovery of the previous wallet or allocator must not revive a stale review.
	$: if (!busy && !feedback && !valid) feedback = expired;
	$: if (expiresAt) scheduleExpiry(expiresAt);
	$: amount = readPositionCap(input);
	$: title = change.kind === 'equity' ? 'Reset equity baselines' : change.kind === 'clear'
		? 'Remove the position cap' : 'Set a position cap';

	onMount(() => {
		dialog.showModal();
		back.focus();
	});
	onDestroy(() => clearTimeout(timer));

	function scheduleExpiry(deadline: number) {
		clearTimeout(timer);
		timer = setTimeout(() => {
			if (!busy && !feedback) feedback = expired;
		}, Math.max(0, deadline - Date.now()));
	}

	function close() {
		if (busy) return;
		dialog.close();
		dismiss();
	}

	async function apply() {
		if (busy || feedback || (change.kind === 'cap' && !amount)) return;
		if (!valid || Date.now() >= expiresAt) {
			feedback = expired;
			refresh();
			return;
		}
		if (editing) {
			editing = false;
			await tick();
			back.focus();
			return;
		}
		busy = true;
		try {
			if (change.kind === 'equity') {
				const saved = await rebaselineEquityAnchors(accountScope);
				if (saved.ok !== true || !Number.isFinite(saved.equity)) throw new Error('Equity reset unconfirmed. Refresh Risk to verify the baselines.');
				feedback = `The high-water mark and daily starting equity now use ${formatUsd(saved.equity)}.`;
			} else {
				const value = change.kind === 'clear' ? null : amount!;
				const saved = await setLiveNotionalCeiling(change.strategy, value, accountScope);
				if (saved.ok !== true || saved.strategy_id !== change.strategy ||
					(value === null ? saved.ceiling !== null : saved.ceiling?.ceiling_usd !== value)) {
					throw new Error('The cap change was not confirmed. Refresh Risk before retrying.');
				}
				feedback = value === null ? `${change.strategy} now uses system sizing.`
					: `Saved a ${formatUsd(value)} maximum position for ${change.strategy}.`;
			}
			complete = true;
		} catch (error) {
			feedback = error instanceof Error ? error.message : 'Change unconfirmed. Refresh Risk before retrying.';
		} finally {
			busy = false;
			triggerHeartbeat();
			refresh();
			await tick();
			back?.focus();
		}
	}
</script>

<dialog bind:this={dialog} aria-labelledby="limit-review-title" on:cancel|preventDefault={close}
	class="m-auto max-h-[90dvh] w-[min(92vw,28rem)] space-y-4 overflow-y-auto rounded-lg border border-sc-line2 bg-sc-panel p-5 text-sm text-sc-ink shadow-2xl backdrop:bg-black/70">
	<div>
		<p class="mb-1 text-xs {network === 'testnet' ? 'text-emerald-400' : 'text-red-400'}">{exchangeLabel(network)}</p>
		<h2 id="limit-review-title" class="text-lg font-semibold">{title}</h2>
	</div>
	{#if feedback}
		<p role={complete ? 'status' : 'alert'} class={complete ? 'text-sc-ink' : 'text-red-400'}>{feedback}</p>
	{:else if change.kind === 'equity'}
		<p>Replace the high-water mark and daily starting equity with a fresh balance from the trading wallets. Drawdown and daily returns will restart from this balance.</p>
		<p class="text-sc-ink2">Use this after verifying a deposit or correcting a bad reading. Existing trading halts stay in effect.</p>
	{:else}
		<p class="break-words font-mono">{change.strategy}</p>
		{#if change.current}<p>Current manual cap <strong>{formatUsd(change.current)}</strong> per asset</p>{/if}
		{#if editing}
			<label class="block">
				Maximum position per asset (USD)
				<input class="mt-1 block w-full rounded border border-sc-line2 bg-sc-bg px-3 py-2 text-sc-ink"
					type="text" inputmode="decimal" autocomplete="off" bind:value={input} />
			</label>
			{#if !amount}<p class="text-xs text-amber-300">Enter at least $0.01 with up to two decimal places. To remove a cap, choose Use system.</p>{/if}
		{:else if change.kind === 'clear'}
			<p>Remove the manual cap and use system sizing. This may increase the amount that can be traded.</p>
		{:else}
			<p>Set the maximum size of each live position to <strong>{formatUsd(amount)}</strong>. This limits position size. Losses depend on execution and market prices.</p>
		{/if}
		<p class="text-sc-ink2">System sizing{change.slice ? ` is currently ${formatUsd(change.slice)} and` : ''} changes with the account and strategy count. The lower limit applies.</p>
	{/if}
	<div class="flex flex-wrap justify-end gap-2 border-t border-sc-line pt-4">
		<button type="button" class="terminal-button" bind:this={back} on:click={close} disabled={busy}>{feedback ? 'Done' : 'Cancel'}</button>
		{#if !feedback}
			<button type="button" class={editing ? 'terminal-button-primary' : 'terminal-button-danger'}
				on:click={apply} disabled={busy || (editing && !amount)}>
				{busy ? 'Saving…' : editing ? 'Review amount' : change.kind === 'clear' ? 'Remove cap' : change.kind === 'equity' ? 'Reset baselines' : 'Save cap'}
			</button>
		{/if}
	</div>
</dialog>
