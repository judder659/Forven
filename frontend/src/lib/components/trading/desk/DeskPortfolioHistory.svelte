<script lang="ts">
	import type { ForvenEquityHistory } from '$lib/api';
	import { coverageNote } from '$lib/utils/netMeasurement';
	import { fmtUsd, parseTs, toneClass } from '$lib/utils/tradingDesk/format';
	import type { FillHistory } from '$lib/utils/tradingDesk/stats';
	import DeskEquityChart from './DeskEquityChart.svelte';

	import type { exposureOf } from '$lib/utils/tradingDesk/portfolio';

	export let exposure: ReturnType<typeof exposureOf>;
	export let openPnl: number | null;
	export let equity: ForvenEquityHistory | null;
	export let realized: { time: number; value: number }[];
	export let unavailable: boolean;
	export let fillHistory: FillHistory;
	export let mode: 'live' | 'paper';
	export let now: number;
	let account = mode === 'live';
	let days = 0;
	$: label = account ? 'Estimated live equity' : 'Realized P&L · current strategies';
	$: issue = unavailable ? 'Account data unavailable'
		: account ? coverageNote(equity) || (!equity ? 'No account history available' : '')
		: fillHistory !== 'complete' ? 'Complete trade history required' : '';
	$: series = account ? (equity?.curve ?? []).flatMap(point => {
		const time = parseTs(point.time);
		return time === null || !Number.isFinite(point.value) ? [] : [{ time, value: point.value }];
	}) : realized;
	$: curve = days ? series.filter(point => point.time >= now - days * 86_400_000) : series;
	$: base = days ? curve[0]?.value : account ? equity?.base : 0;
	$: end = curve.at(-1)?.value;
	$: change = !issue && end != null && base != null ? end - base : null;
	$: total = fillHistory === 'complete' && !unavailable ? realized.at(-1)?.value : null;
</script>

<section class="grid min-w-0 gap-4 rounded-xl border border-sc-line bg-sc-panel p-4" aria-label="Portfolio history">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div class="grid gap-1">
			{#if mode === 'live'}
				<select aria-label="Portfolio series" class="rounded bg-sc-panel text-sm text-sc-ink2" bind:value={account}>
					<option value={true}>Estimated live equity</option>
					<option value={false}>Realized P&amp;L · current strategies</option>
				</select>
			{:else}<h2 class="text-sm text-sc-ink2">{label}</h2>{/if}
			{#if !issue && curve.length}<b class="value tabular-nums">{fmtUsd(curve.at(-1)?.value, {signed: !account})}</b>{/if}
			{#if change !== null && curve.length > 1}
				<div class={toneClass(change)}>{fmtUsd(change, {signed:true})} <small class="text-sc-ink3">· {days ? 'in range' : 'since inception'}</small></div>
			{/if}
		</div>
		<div class="flex rounded-lg bg-sc-bg p-1" role="group" aria-label="History range">
			{#each [1,7,30,90,0] as period}
				<button type="button" aria-pressed={days===period} class="rounded-md px-2.5 py-1 text-xs text-sc-ink3 aria-pressed:bg-sc-raise aria-pressed:text-sc-ink" on:click={() => days=period}>{period === 1 ? '1D' : period === 7 ? '1W' : period === 30 ? '1M' : period === 90 ? '3M' : 'All'}</button>
			{/each}
		</div>
	</div>
	{#if issue}<p class="text-sm text-amber-300">{issue}</p>
	{:else if curve.length < 2 || base == null}<p class="py-8 text-center text-sm text-sc-ink3">Not enough recorded points in this range.</p>
	{:else}
		<DeskEquityChart portfolio history={{base,curve}} {label} />
		<p class="text-xs text-sc-ink3">{account ? 'Reconstructed from recorded live closes and an estimated starting balance' : 'Cumulative net at each close, excluding open positions'}. Range changes the dates shown.</p>
	{/if}
	<div class="metrics">
		<div>Open P&amp;L<b class={toneClass(openPnl)}>{fmtUsd(openPnl, {signed:true})}</b></div>
		<div>Realized net<b class={toneClass(total)}>{fmtUsd(total, {signed:true})}</b></div>
		<div>Net exposure<b>{fmtUsd(exposure?.net, {signed:true})}</b></div>
		<div>Risk to stops<b>{fmtUsd(exposure?.toStops)}</b></div>
	</div>
</section>

<style>
	section {padding:var(--pad)}
	.value {font-size:clamp(28px,3vw,42px);letter-spacing:-1.2px}
	.metrics {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));padding-top:18px;border-top:1px solid var(--line);color:var(--muted);font-size:12px;row-gap:16px}
	.metrics div+div {padding-left:16px;border-left:1px solid var(--line)}
	.metrics b {display:block;font-size:18px;margin-top:6px;overflow-wrap:anywhere}
	.metrics b:not([class]) {color:white}
	@container(max-width:750px){.metrics{grid-template-columns:1fr 1fr}.metrics div:nth-child(3){padding:0;border:0}}
</style>
