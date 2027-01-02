<script lang="ts">
	import { pilot } from '$lib/stores/pilot';
	$: shared = $pilot.mode!=='compare' && $pilot.mode!=='slots';
	import { onMount, tick } from 'svelte';
	import { getForvenDashboard, getForvenRisk, getSystemStatus, resetTradingHalt, setSystemMode, triggerEmergencyHalt } from '$lib/api/forven';
	import { forvenDashboard, shellHealth } from '$lib/stores/forven';
	import { triggerHeartbeat } from '$lib/stores/heartbeat';
	import { describeHalt, haltIdentity, modes, operatorReview, systemModeDescription, type Review } from '$lib/stores/operatorReview';
	import { exchangeLabel, liveNetwork } from '$lib/utils/liveDashboard';
	import { resettableHalt } from '$lib/utils/tradingDesk/gates';

	export let review: Review;

	let dialog: HTMLDialogElement;
	let cancel: HTMLButtonElement;
	let busy = false;
	let outcome: { ok: boolean; message: string } | null = null;
	$: mode = review.kind === 'mode' ? review.target : null;
	$: label = modes.find(item => item.value === mode)?.label ?? '';
	$: title = review.kind === 'halt' ? 'Emergency Halt' : review.kind === 'reset' ? 'Reset Trading Halt' : `Switch to ${label} mode`;
	$: confirmLabel = review.kind === 'halt' ? (shared ? 'Pause and request exits':'Pause and close live positions') : review.kind === 'reset' ? 'Reset halt' : `Switch to ${label}`;
	$: danger = mode === null || mode === 'auto';

	function dismiss(): void {
		if (busy) return;
		dialog.close();
		operatorReview.set(null);
	}

	onMount(() => {
		dialog.showModal();
		cancel.focus();
		function keys(event: KeyboardEvent) {
			if (event.key !== 'Tab') return;
			const controls = [...dialog.querySelectorAll<HTMLElement>('button:not(:disabled), a[href]')];
			const first = controls[0];
			const last = controls.at(-1);
			if (!first || !last) { event.preventDefault(); return; }
			if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
			if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
		}
		dialog.addEventListener('keydown', keys);
		return () => dialog.removeEventListener('keydown', keys);
	});

	async function confirm(): Promise<void> {
		if (busy || outcome) return;
		busy = true;
		try {
			// Keep emergency exits available during an outage. A known switch
			// between accounts, even on one network, invalidates the review.
			const network = liveNetwork($forvenDashboard);
			const scope = $forvenDashboard?.account?.account_scope;
			if ((network && review.network && network !== review.network)
				|| (scope && review.accountScope && scope !== review.accountScope)) {
				throw new Error('The exchange account changed. Review this action again.');
			}
			if (review.kind === 'halt') {
				outcome = describeHalt(await triggerEmergencyHalt());
			} else if (review.kind === 'reset') {
				const [dashboard, risk] = await Promise.all([getForvenDashboard(), getForvenRisk()]);
				if (!resettableHalt(dashboard, risk) || haltIdentity(dashboard, risk) !== review.identity) {
					throw new Error('The halt or account changed. Review Risk before resetting.');
				}
				const result = await resetTradingHalt(review.accountScope);
				if (result.ok !== true || typeof result.trading_allowed !== 'boolean') {
					throw new Error('Reset unconfirmed. Check Risk before trying again.');
				}
				outcome = result.trading_allowed
					? { ok: true, message: 'Halt reset. New entries are subject to the current risk limits.' }
					: { ok: false, message: `Reset completed. Trading is still blocked. ${result.trading_reason || 'Check Risk for details.'}` };
			} else {
				const status = await getSystemStatus();
				if (status.system_mode !== review.current || (status.system_mode_at ?? null) !== review.changedAt) {
					throw new Error('Autonomy changed. Review the current mode before switching.');
				}
				const result = await setSystemMode(review.target, {
					system_mode: review.current,
					system_mode_at: review.changedAt,
				});
				if (result.ok !== true || result.system_mode !== review.target) {
					throw new Error('Mode change unconfirmed. Refresh status before trying again.');
				}
				forvenDashboard.update(current => current && ({ ...current, system_mode: result.system_mode,
					system_mode_at: result.system_mode_at, generation_paused: result.generation_paused,
					paused_manual_counts: result.paused_manual_counts }));
				outcome = { ok: true, message: `${label} mode enabled. Existing trading halts remain in effect.` };
			}
		} catch (error) {
			const message = error instanceof Error ? error.message : 'Outcome unknown. Refresh status before trying again.';
			outcome = { ok: false, message: review.kind === 'halt'
				? `${message} Verify the trading pause, positions and open orders at the venue immediately.` : message };
		} finally {
			busy = false;
			if (review.kind !== 'mode') {
				shellHealth.set('checking');
				window.dispatchEvent(new Event('forven:risk-action'));
			}
			triggerHeartbeat();
			await tick();
			cancel?.focus();
		}
	}
</script>

<dialog bind:this={dialog} aria-labelledby="operator-review-title" aria-describedby="operator-review-copy"
	on:cancel|preventDefault={dismiss}
	class="m-auto max-h-[90dvh] w-[min(92vw,29rem)] overflow-y-auto rounded-lg border border-sc-line2 bg-sc-panel p-0 text-sc-ink shadow-2xl backdrop:bg-black/70">
	<div class="space-y-4 p-5">
		<div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
			<h2 id="operator-review-title" class="text-lg font-semibold">{title}</h2>
			<span class="text-xs font-semibold {review.network === 'testnet' ? 'text-emerald-400' : 'text-red-400'}">
				{shared ? $pilot.view ? exchangeLabel($pilot.view.network) : 'Network unknown · real funds possible' : review.network ? exchangeLabel(review.network) : 'Network unknown · real funds possible'}
			</span>
		</div>
		<div id="operator-review-copy" class="space-y-2 text-sm leading-relaxed text-sc-ink2">
			{#if outcome}
				<p role={outcome.ok ? 'status' : 'alert'} class={outcome.ok ? 'text-sc-ink' : 'text-red-400'}>{outcome.message}</p>
				{#if review.kind === 'halt'}
					<a href="/live-trades" on:click={dismiss} class="inline-block text-sc-accent underline">Review live positions</a>
				{:else if !outcome.ok}
					<a href="/risk" on:click={dismiss} class="inline-block text-sc-accent underline">Review Risk</a>
				{/if}
			{:else if busy}
				<p role="status">Waiting for confirmation. Do not repeat the action.</p>
				{#if review.kind === 'halt'}<p>Check the venue directly if you need to monitor open orders while you wait.</p>{/if}
			{:else if review.kind === 'halt'}
				{#if shared}
					<p>Pause the application and request emergency exits. Automatic reductions require an active signer and explicit emergency authority. Opposing strategies can remain open even if the exchange is flat.</p>
					<p>Use the independent operator console and confirm the result directly at the exchange.</p>
				{:else}
				<p>Forven will pause new entries and request market exits for live positions across <strong>all configured wallets</strong>.</p>
				<p>This affects live trading even when viewing Paper. Paper positions stay open. Check the venue for unfilled exits and open orders.</p>
				{/if}
			{:else if review.kind === 'reset'}
				{#if shared}
					<p>This clears the application pause, drawdown kill switch and daily loss halt. An emergency hold on the shared pool requires separate resolution.</p>
				{:else}
					<p>This clears the trading pause, drawdown kill switch and daily loss halt. New live orders may resume immediately.</p>
				{/if}
				<p>Confirm only after resolving the cause and checking all wallets and outstanding orders.</p>
			{:else}
				<p>{systemModeDescription(review.target)}</p>
			{/if}
		</div>
		<div class="flex flex-wrap justify-end gap-2 border-t border-sc-line pt-4">
			<button type="button" bind:this={cancel} class="terminal-button" disabled={busy} on:click={dismiss}>
				{outcome ? 'Done' : 'Cancel'}
			</button>
			{#if !outcome}
				<button type="button" disabled={busy} on:click={confirm}
					class={danger ? 'terminal-button-danger' : 'terminal-button-primary'}>
					{busy ? 'Waiting…' : confirmLabel}
				</button>
			{/if}
		</div>
	</div>
</dialog>
