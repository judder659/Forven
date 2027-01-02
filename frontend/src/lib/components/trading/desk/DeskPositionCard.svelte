<script lang="ts" context="module">
	export type PositionActionKind = 'close' | 'partial' | 'breakeven' | 'flip' | 'pause' | 'resume' | 'setStop' | 'clearStop' | 'setTarget' | 'clearTarget';
	export interface PositionAction {
		kind: PositionActionKind;
		pct?: number;
		price?: number;
	}
</script>

<script lang="ts">
	/** One open leg: P&L in dollars and R, the price ladder, protection, funding and controls. */
	import DeskIcon from './DeskIcon.svelte';
	import { createEventDispatcher, tick } from 'svelte';
	import type { AssetMarketContext, DeskMode } from '$lib/api/desk';
	import { cap1, dur, fmtPct, fmtPx, fmtQty, fmtUsd, num, pxDigits, toneClass, MINUS } from '$lib/utils/tradingDesk/format';
	import { fundingFlowText, positionFundingPerHour } from '$lib/utils/tradingDesk/market';
	import { ladder, stopPnlUsd, type Leg, type LegMath } from '$lib/utils/tradingDesk/position';

	export let mode: DeskMode;
	export let readOnly = false;
	export let leg: Leg;
	export let math: LegMath | null;
	export let sessionWarning: string | null = null;
	export let exitPending = false;
	export let asset: string;
	export let timeframe: string;
	export let leverage = 1;
	export let market: AssetMarketContext | null = null;
	export let busy = false;
	export let legIndex = 0;
	export let legCount = 1;

	const dispatch = createEventDispatcher<{ action: PositionAction }>();

	let stopInput: string | number | null = '';
	let targetInput: string | number | null = '';
	let actionPanel: 'edit' | 'reduce' | null = null;

	async function toggleActions(panel: 'edit' | 'reduce', button: HTMLButtonElement) {
		actionPanel = actionPanel === panel ? null : panel;
		await tick();
		if (actionPanel) button.closest('.actions')?.nextElementSibling?.scrollIntoView?.({block:'nearest'});
	}

	let lastLegId = '';
	$: if (leg.id !== lastLegId) {
		lastLegId = leg.id;
		actionPanel = null;
		stopInput = leg.stop !== null ? Number(leg.stop.toFixed(pxDigits(leg.stop))) : '';
		targetInput = leg.takeProfit !== null ? Number(leg.takeProfit.toFixed(pxDigits(leg.takeProfit))) : '';
	}

	$: stopPnl = stopPnlUsd(leg, math, leg.stop);
	$: geometry = math ? ladder(leg, math.mark) : null;
	$: fundingPerHour = math ? positionFundingPerHour(leg.side, leg.size, math.mark, market?.funding?.rate_hourly) : null;
	$: waiting = leg.entryUnconfirmed || leg.pendingOpen || leg.pendingClose || exitPending || sessionWarning;
	$: controllable = leg.primary;
	$: stopValue = num(stopInput);
	$: targetValue = num(targetInput);
	$: stopUnchanged = stopValue !== null && leg.stop !== null && Math.abs(stopValue - leg.stop) < 1e-9;
	$: targetUnchanged = targetValue !== null && leg.takeProfit !== null && Math.abs(targetValue - leg.takeProfit) < 1e-9;

	const act = 'rounded border border-sc-line2 bg-sc-panel px-1 py-1.5 text-[12px] text-sc-ink hover:border-sc-ink4 disabled:cursor-not-allowed disabled:opacity-45';
	const input = 'w-full min-w-0 rounded border border-sc-line2 bg-sc-bg px-2 py-1 font-plex-mono text-[12px] text-sc-ink focus:border-sc-ink4 focus:outline-none';
	const btn = 'whitespace-nowrap rounded-md border border-sc-line2 bg-sc-panel2 px-2.5 py-1 text-[12px] font-medium text-sc-ink hover:border-sc-ink4 disabled:cursor-not-allowed disabled:opacity-45';

	function labelStyle(anchor: 'start' | 'middle' | 'end', at: number): string {
		const shift = anchor === 'end' ? '-100%' : anchor === 'start' ? '0' : '-50%';
		return `left:${Math.max(0, Math.min(100, at))}%;transform:translateX(${shift})`;
	}
</script>

<article class="grid min-w-0 gap-3 border-b border-sc-line pb-3 last:border-0 last:pb-0" data-testid="desk-position-card">
	{#if readOnly}
		<p class="text-[12px] text-amber-300">Recorded leg only. Verify its current exposure and stops on Hyperliquid.</p>
	{/if}
	{#if waiting || !math || !geometry}
	<div class="flex flex-wrap items-center gap-x-2.5 gap-y-1">
		<span class={`rounded-full border px-2 text-[11.5px] ${leg.side === 'long' ? 'border-[#139a9f]/55 text-[#5ccac4]' : 'border-[#e0663f]/55 text-[#f2956f]'}`}>{cap1(leg.side)}</span>
		<b class="font-plex-mono font-medium text-sc-ink">{leg.entryUnconfirmed ? 'Requested ' : ''}{fmtQty(leg.size)} {asset}</b>
		<span class="text-[12px] text-sc-ink3">{leverage}× · {mode === 'live' ? (leg.book ? `${leg.book} wallet` : 'main wallet') : 'paper book'}</span>
		{#if legCount > 1}<span class="rounded-full border border-sc-line2 px-2 text-[11px] text-sc-ink2">Leg {legIndex + 1} of {legCount}</span>{/if}
		{#if leg.manualPause}<span class="rounded-full border border-[#e7b24a]/45 px-2 text-[11px] text-[#e7b24a]">Auto-management paused</span>{/if}
	</div>
		<div class="rounded border border-amber-700/60 bg-amber-950/20 p-3 text-[13px] leading-relaxed text-amber-200"
			role="alert" data-testid="desk-reconciliation">
			{leg.warning || sessionWarning || (waiting ? 'Confirmation pending. Verify your positions and orders at the venue.' : 'Mark unavailable. Refresh the desk to check the current price.')}
			{#if !math}<p class="mt-1 text-sc-ink2">Open P&amp;L unavailable.</p>{/if}
		</div>
		{#if !readOnly && controllable && !exitPending && !leg.pendingClose}
			<button type="button" class={`${act} border-[#e5574f]/50 text-[#f3a39d]`} disabled={busy} on:click={() => dispatch('action', { kind: 'close' })}>Close</button>
		{/if}
	{:else}
		<div class="manage">
			<div>
				<div class="pair">
					<span>Open P&amp;L</span>
					{#if legCount > 1}<small>Leg {legIndex + 1} of {legCount}</small>{/if}
					<b class="side" class:short={leg.side === 'short'}><DeskIcon name={leg.side === 'long' ? 'rise' : 'fall'} size={12}/>{cap1(leg.side)}</b>
				</div>
				<div class={`profit ${toneClass(math.pnl)}`}>
					{fmtUsd(math.pnl, { signed:true })}
					{#if math.r !== null}
						<span title="R uses the distance from entry to the recorded stop">{math.r >= 0 ? '+' : MINUS}{Math.abs(math.r).toFixed(2)}R <DeskIcon name="info" size={12} /></span>
					{/if}
				</div>
				<small>{fmtQty(leg.size)} {asset} · {leverage}× · {math.heldMs !== null ? dur(math.heldMs) : '—'}{mode === 'live' ? ` · ${leg.book || 'main'} wallet` : ''}</small>
				{#if leg.manualPause}<p class="text-xs text-amber-300">Auto-management paused</p>{/if}
			</div>
			<div class="levels">
				<div class="pair"><span>Entry</span><b>${fmtPx(leg.entry)}</b></div>
				<div class="pair"><span>Stop loss</span><b class:text-amber-300={leg.stop === null}>{leg.stop !== null ? '$'+fmtPx(leg.stop) : 'No stop'}</b></div>
				<div class="pair"><span>Take profit</span><b>{leg.takeProfit !== null ? '$'+fmtPx(leg.takeProfit) : 'Strategy exit'}</b></div>
			</div>
			<div class="estimate">
				<div class="pair"><span>Est. P&amp;L at stop</span><b class={toneClass(stopPnl)}>{fmtUsd(stopPnl, { signed:true })}</b></div>
			</div>
		</div>
		{#if !readOnly && controllable}
			<div class="actions">
				<button type="button" disabled={busy} aria-expanded={actionPanel==='edit'} on:click={event => toggleActions('edit', event.currentTarget)}>Edit exits</button>
				<div class="split">
					<button type="button" disabled={busy} aria-expanded={actionPanel==='reduce'} on:click={event => toggleActions('reduce', event.currentTarget)}>Reduce</button>
					<span aria-hidden="true">/</span>
					<button type="button" disabled={busy} on:click={() => dispatch('action', { kind: 'close' })}>Close</button>
				</div>
			</div>
			{#if actionPanel === 'reduce'}
				<div class="grid grid-cols-2 gap-2">
					{#each [25,50] as pct}
						<button type="button" class={act} disabled={busy} on:click={() => dispatch('action', {kind:'partial',pct})}>Close {pct}%</button>
					{/each}
				</div>
			{:else if actionPanel === 'edit'}
				<div class="mt-2 grid gap-2">
					<div class="grid grid-cols-3 gap-1.5">
						<button
							type="button"
							class={act}
							disabled={busy || !math.inProfit}
							title={math.inProfit ? 'Move the stop to the entry price' : `Price must be past entry first (${leg.side === 'short' ? 'below' : 'above'} ${fmtPx(leg.entry)})`}
							on:click={() => dispatch('action', { kind: 'breakeven' })}
						>Stop to entry</button>
						<button type="button" class={act} disabled={busy} on:click={() => dispatch('action', { kind: 'flip' })}>Flip</button>
						<button type="button" class={act} disabled={busy} on:click={() => dispatch('action', { kind: leg.manualPause ? 'resume' : 'pause' })}>{leg.manualPause ? 'Resume auto' : 'Pause auto'}</button>
					</div>
					<div class="grid grid-cols-[44px_minmax(0,1fr)_auto_auto] items-center gap-1.5">
						<label class="text-[12px] text-sc-ink3" for={`stop-${leg.id}`}>Stop</label>
						<input id={`stop-${leg.id}`} class={input} type="number" step="any" bind:value={stopInput} disabled={busy} />
						<button type="button" class={btn} disabled={busy || stopValue === null || stopValue <= 0 || stopUnchanged} on:click={() => stopValue !== null && dispatch('action', { kind: 'setStop', price: stopValue })}>Move</button>
						<button type="button" class={btn} disabled={busy || leg.stop === null || mode === 'live'} title={mode === 'live' ? 'A live position keeps a stop; move it instead' : 'Remove the stop'} on:click={() => dispatch('action', { kind: 'clearStop' })}>Clear</button>
					</div>
					<div class="grid grid-cols-[44px_minmax(0,1fr)_auto_auto] items-center gap-1.5">
						<label class="text-[12px] text-sc-ink3" for={`target-${leg.id}`}>Target</label>
						<input id={`target-${leg.id}`} class={input} type="number" step="any" placeholder="none" bind:value={targetInput} disabled={busy} />
						<button type="button" class={btn} disabled={busy || targetValue === null || targetValue <= 0 || targetUnchanged} on:click={() => targetValue !== null && dispatch('action', { kind: 'setTarget', price: targetValue })}>Set</button>
						<button type="button" class={btn} disabled={busy || leg.takeProfit === null} on:click={() => dispatch('action', { kind: 'clearTarget' })}>Clear</button>
					</div>
				</div>
			{/if}
		{:else if !readOnly}
			<p class="text-[12px] text-sc-ink3">Manual controls act on the first leg. This {leg.side} leg closes by the strategy{mode === 'live' ? ' or on the exchange' : ''}.</p>
		{/if}
		<details class="text-xs text-sc-ink3">
			<summary class="cursor-pointer">Price ladder, margin &amp; funding</summary>
			{#if leg.stop !== null}
				<p>Stop P&amp;L excludes exit fees and slippage.{mode === 'live' ? ' Check the reduce-only stop at the venue.' : ''}</p>
			{/if}
			<p>Mark {fmtPx(math.mark)} · Value {fmtUsd(math.notional)} · {fmtPct(math.pnlPctOfMargin)} of margin</p>
			{#if leg.stopSource}<p>Stop source · {leg.stopSource.replace(/_/g, ' ')}</p>{/if}
			<div class="relative mx-1.5 mt-1 h-14" aria-label="Stop, entry, mark and target on one scale">
				<div class="absolute inset-x-0 top-6 h-1.5 rounded bg-sc-line2"></div>
				{#if geometry.lossZone}<i class="absolute top-6 h-1.5 bg-[#e0663f]/45" style={`left:${geometry.lossZone.from}%;width:${geometry.lossZone.to - geometry.lossZone.from}%`}></i>{/if}
				<i class="absolute top-6 h-1.5 bg-[#139a9f]/45" style={`left:${geometry.gainZone.from}%;width:${geometry.gainZone.to - geometry.gainZone.from}%`}></i>
				{#each geometry.marks as mark (mark.key)}
					{#if mark.key === 'mark'}
						<i class="absolute top-[21px] -ml-1.5 h-3 w-3 rounded-full border-2 border-sc-panel2 bg-sc-ink" style={`left:${mark.at}%`} title={`Mark ${fmtPx(mark.price)}`}></i>
					{:else}
						<i class={`absolute top-[18px] -ml-px h-[18px] w-0.5 ${mark.key === 'stop' ? 'bg-[#e0663f]' : mark.key === 'target' ? 'bg-[#139a9f]' : 'bg-sc-ink2'}`} style={`left:${mark.at}%`}></i>
					{/if}
					{#if !mark.hideLabel}
						<span class={`absolute whitespace-nowrap text-[11px] text-sc-ink3 ${mark.row === 'top' ? 'top-0' : 'top-10'}`} style={labelStyle(mark.anchor, mark.at)}>
							{mark.key === 'stop' ? 'Stop' : mark.key === 'target' ? 'Target' : mark.key === 'entry' ? 'Entry' : 'Mark'}
							<b class="font-plex-mono font-medium text-sc-ink2">{fmtPx(mark.price)}</b>
						</span>
					{/if}
				{/each}
			</div>

			<p class="mt-2">Margin {fmtUsd(math.margin)} · {math.barsHeld ?? '—'} × {timeframe} bars</p>
			<p>{fundingFlowText(fundingPerHour)}{market?.funding ? ` at ${fmtPct(market.funding.rate_hourly * 100, 4, false)}/h` : ''}.</p>
		</details>
	{/if}
</article>

<style>
	article {font-size:13px;align-content:start}
	.manage {display:grid;gap:18px;align-content:space-evenly;min-height:276px}
	.pair,.profit,.side,.profit span,.split {display:flex;align-items:center;gap:6px}
	.pair {justify-content:space-between}
	.pair span,small {color:var(--muted)}
	small {font-size:12px}
	.profit {font-size:27px;letter-spacing:-.85px;font-weight:620;flex-wrap:wrap;gap:9px;margin:2px 0}
	.side,.profit span {color:var(--gain);background:color-mix(in srgb,currentColor 10%,transparent);font-size:11.5px;padding:3px 7px;border-radius:6px;gap:4px;letter-spacing:0}
	.side.short{color:var(--loss)}
	.profit span {color:inherit}
	.levels {display:grid;gap:10px;border-block:1px solid var(--line);padding-block:15px}
	.actions {display:grid;grid-template-columns:1fr 1fr;gap:9px;font-weight:600}
	.actions>button {border:1px solid var(--line);border-radius:8px}
	.actions button {min-height:38px}
	.actions button:disabled {opacity:.5}
	.split {color:var(--bg-primary);background:var(--desk-accent);border-radius:8px;justify-content:center;gap:0}
	.split button {padding:0 6px}
	.split button:last-child {text-transform:lowercase}
	.actions button:hover {text-decoration:underline}
	article>details {font-size:11px}
	@container (max-width:939px) {
		.manage{min-height:0;grid-template-columns:1fr 1fr;align-items:center}
		.levels{border:0;padding:0}
		.estimate{grid-column:1/-1}
	}
	@container (max-width:510px) {
		.manage{grid-template-columns:1fr;gap:12px}
		.levels{border-block:1px solid var(--line);padding-block:10px}
	}
</style>
