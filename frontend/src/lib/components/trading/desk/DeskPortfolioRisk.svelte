<script lang="ts">
	import DeskIcon from './DeskIcon.svelte';
	import type { ForvenRiskStatus } from '$lib/api';
	import type { DeskMode } from '$lib/api/desk';
	import { type exposureOf, liveBudget } from '$lib/utils/tradingDesk/portfolio';
	import { fmtPct, fmtUsd, toneClass } from '$lib/utils/tradingDesk/format';

	export let mode: DeskMode;
	export let book: ReturnType<typeof exposureOf>;
	export let risk: ForvenRiskStatus | null;
	export let readOnly: boolean;

	let expanded = false;
	let shock = -5;
	$: budget = liveBudget(risk);
	$: share = book?.gross ? 100 * book.long / book.gross : 0;
	const dollars = (amount: number) => fmtUsd(amount, { digits: 0 });
</script>

<section class="grid min-w-0 gap-5 rounded-xl border border-sc-line bg-sc-panel text-[13px] tabular-nums text-sc-ink" aria-label="Portfolio risk" data-testid="desk-portfolio-risk">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h2 class="text-base font-semibold">Portfolio risk</h2>
		<button type="button" class="inline-flex items-center gap-2 font-semibold text-sc-accent hover:underline disabled:opacity-50" disabled={!book?.count} aria-expanded={expanded && !!book?.count} on:click={() => expanded = !expanded}>
			{expanded && book?.count ? 'Hide scenario' : 'Stress test'} <DeskIcon name={expanded ? 'down' : 'arrow'} size={14} />
		</button>
	</div>
	{#if !book}
		<p class="text-amber-300">Exposure unavailable. Check current marks, account status and pending confirmations.</p>
	{:else}
		{#if readOnly}<p class="text-xs text-amber-200">Recorded strategy legs only. Check Exchange details for current wallet exposure.</p>{/if}
		<div>
			<div class="pair"><span>Gross exposure</span><b>{fmtUsd(book.gross)}</b></div>
			<div class="track" aria-hidden="true">
				<i class="bg-[#53deb1]" style:width={`${share}%`}></i>
				<i class="bg-[#ff8291]" style:width={`${book.gross ? 100-share : 0}%`}></i>
			</div>
			<div class="pair text-xs"><span><i class="dot bg-[#53deb1]"></i>Long {dollars(book.long)}</span><span><i class="dot bg-[#ff8291]"></i>Short {dollars(book.short)}</span></div>
		</div>
		{#if mode === 'live' && !readOnly}
			<div>
				<div class="pair"><span>{budget.shared ? 'Normal risk budget' : 'Stop risk budget'}</span><b>{fmtPct(budget.percent, 1, false)}</b></div>
				{#if budget.percent !== null && budget.limit !== null && budget.used !== null}
					<div class="track segmented" aria-hidden="true"><i class={budget.percent >= 100 ? 'bg-red-400' : 'bg-sc-accent'} style:width={`${Math.min(100, budget.percent)}%`}></i></div>
					<div class="pair text-xs"><span>{fmtUsd(budget.used)} of {fmtUsd(budget.limit)}</span><span>{fmtUsd(Math.abs(budget.limit-budget.used))} {budget.used > budget.limit ? 'over' : 'left'}</span></div>
				{:else}<p class="mt-1 text-xs text-amber-300">Current budget unavailable</p>{/if}
			</div>
		{:else}
		<div>
			<div class="pair"><span>Risk from marks to stops</span><b>{fmtUsd(book.toStops)}</b></div>
			<p class="mt-1 text-xs text-sc-ink3">{mode === 'paper' ? 'Across independent paper books. ' : ''}Before fees and slippage.{mode === 'live' ? ' Verify stops at the venue.' : ''}</p>
		</div>
		{/if}
		<div class="pair border-t border-sc-line pt-4"><span class="inline-flex items-center gap-2" title="Verify protective orders at the venue"><DeskIcon name="shield" /> Recorded stops</span><b class={book.count !== book.stops ? 'text-amber-300' : 'text-[#53deb1]'}>{book.count ? `${book.stops} / ${book.count}` : 'No positions'}</b></div>
		<div class="pair border-t border-sc-line pt-4"><span>Net exposure</span><b>{book.net > 0 ? 'Long' : book.net < 0 ? 'Short' : 'Flat'} · {fmtUsd(Math.abs(book.net))}</b></div>
		{#if expanded && book.count}
			<div class="grid gap-3 border-t border-sc-line pt-4" data-testid="desk-stress">
				<p class="text-xs text-sc-ink2">Move every mark together before any exits fill. Excludes fees, slippage and liquidations.</p>
				<div role="group" aria-label="Market move" class="grid grid-cols-3 gap-1">
					{#each [-15, -10, -5, 5, 10, 15] as move}
						<button type="button" class="rounded-md bg-sc-raise py-1.5 text-xs aria-pressed:bg-sc-accent aria-pressed:text-black" aria-pressed={shock === move} on:click={() => shock = move}>{fmtPct(move, 0)}</button>
					{/each}
				</div>
				{#each [...book.assets] as [asset, exposure]}
					<div class="pair"><span>{asset}</span><b class={toneClass(exposure * shock)}>{fmtUsd(exposure * shock / 100, {signed:true})}</b></div>
				{/each}
				<div class="pair" aria-live="polite"><span>Change in P&amp;L</span><b class={toneClass(book.net * shock)}>{fmtUsd(book.net * shock / 100, {signed:true})}</b></div>
			</div>
		{/if}
	{/if}
</section>

<style>
	section {padding:var(--pad);align-content:space-between}
	h2 {letter-spacing:-.3px}
	@container (min-width:940px) {
		section {min-height:375px;padding-block:25px}
	}
	.pair{display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap}
	.pair span{color:var(--muted)}
	.track{height:7px;display:flex;background:var(--border-color);border-radius:3px;overflow:hidden;margin:10px 0}
	.segmented{mask:repeating-linear-gradient(to right,black 0 calc(5% - 2px),transparent calc(5% - 2px) 5%)}
	.dot{display:inline-block;width:6px;height:6px;border-radius:50%;margin:0 6px 2px 0}
</style>
