<script lang="ts">
	import { CHART_THEME } from '$lib/utils/chartTheme';
	/** Wallet cash flows use calendar days. Strategy closes use rolling windows. */
	import { onDestroy, onMount } from 'svelte';
	import type { IChartApi, ISeriesApi, UTCTimestamp } from 'lightweight-charts';
	import type { ForvenEquityHistory } from '$lib/api';
	import type { LiveFleet, WalletWindow } from '$lib/api/dashboard';
	import { formatUsd, pnlTone, realizedChart, realizedSummary, type PnlPoint, type PnlRange } from '$lib/utils/liveDashboard';

	export let history: ForvenEquityHistory | null;
	export let wallet: WalletWindow | null = null;
	export let showCloses = false;
	export let fleet: LiveFleet | null;
	export let range: PnlRange = '30d';

	const RANGES: Array<{ key: PnlRange; label: string }> = [
		{ key: '7d', label: '7D' },
		{ key: '30d', label: '30D' },
		{ key: 'all', label: 'All' },
	];

	let container: HTMLDivElement;
	let chart: IChartApi | null = null;
	let series: ISeriesApi<'Baseline'> | null = null;
	let observer: ResizeObserver | null = null;
	const utcDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });

	$: result = realizedSummary(fleet?.realized?.[range]);
	$: active = showCloses ? null : wallet;
	$: amount = active ? active.net : result.amount;
	$: points = active
		? active.curve.map(p => ({ timestamp: new Date(p.time).toISOString(), value: p.value }))
		: history ? realizedChart(history, fleet, range) : [];
	$: if (series) render(points);

	function render(data: PnlPoint[]) {
		if (!series) return;
		series.setData(
			data.map((point) => ({
				time: Math.floor(Date.parse(point.timestamp) / 1000) as UTCTimestamp,
				value: Math.round(point.value * 100) / 100,
			})),
		);
		chart?.timeScale().fitContent();
	}

	onMount(async () => {
		const { createChart, ColorType, CrosshairMode, LineType } = await import('lightweight-charts');
		if (!container) return;
		chart = createChart(container, {
			width: container.clientWidth,
			height: 180,
			layout: { background: { type: ColorType.Solid, color: CHART_THEME.background }, textColor: CHART_THEME.text, fontFamily: CHART_THEME.fontFamily, fontSize: 11 },
			grid: { vertLines: { visible: false }, horzLines: { color: CHART_THEME.grid } },
			rightPriceScale: { borderColor: CHART_THEME.border },
			timeScale: { borderColor: CHART_THEME.border },
			crosshair: { mode: CrosshairMode.Magnet },
			localization: { priceFormatter: (value: number) => formatUsd(value, true) },
		});
		series = chart.addBaselineSeries({
			baseValue: { type: 'price', price: 0 },
			lineWidth: 2,
			lineType: LineType.WithSteps,
			topLineColor: '#34d399',
			topFillColor1: 'rgba(52, 211, 153, 0.12)',
			topFillColor2: 'rgba(52, 211, 153, 0.02)',
			bottomLineColor: '#f87171',
			bottomFillColor1: 'rgba(248, 113, 113, 0.02)',
			bottomFillColor2: 'rgba(248, 113, 113, 0.12)',
			priceLineVisible: false,
		});
		render(points);
		observer = new ResizeObserver(() => {
			if (chart && container) {
				chart.applyOptions({ width: container.clientWidth });
				chart.timeScale().fitContent();
			}
		});
		observer.observe(container);
	});

	onDestroy(() => {
		observer?.disconnect();
		observer = null;
		chart?.remove();
		chart = null;
		series = null;
	});
</script>

<div class="min-w-0" data-testid="live-pnl">
	<div class="flex flex-wrap items-center justify-between gap-2 pb-2">
		<h2 class="text-[15px] font-semibold text-sc-ink">
			{active ? 'Wallet realized P&L' : result.partial ? 'Measured closes only' : 'Closed trade P&L'}
			{#if amount !== null}
				<span class="ml-1 font-mono normal-case {pnlTone(amount)}">{formatUsd(amount, true)}</span>
			{/if}
		</h2>
		<div class="flex items-center gap-1" role="group" aria-label="P&L window">
			{#each RANGES as option (option.key)}
				<button
					type="button"
					class="rounded-md px-2.5 py-1 text-[13px] {range === option.key
						? 'bg-sc-accent/15 text-sc-accent'
						: 'text-sc-ink3 hover:text-sc-ink'}"
					aria-pressed={range === option.key}
					on:click={() => (range = option.key)}
				>
					{active && option.key === 'all' ? 'All closes' : option.label}
				</button>
			{/each}
		</div>
	</div>
	<div class="flex flex-wrap justify-between gap-x-2 gap-y-1 text-xs">
		{#if active}
			<span class="text-sc-ink2" title="All perpetual fills in the main wallet, including entry fees and signed funding. Excludes open P&L and transfers.">
				{utcDate.format(active.curve[0].time)} – {utcDate.format(active.curve[active.curve.length - 1].time)}
				{new Date(active.curve[active.curve.length - 1].time).toISOString().slice(11, 16)} UTC · {active.fills} fills · after fees and funding
			</span>
		{:else if result.partial}
			<span class="text-amber-300">{result.coverage}{range !== 'all' ? ' in the last ' + range : ' all time'}. Full strategy net is unavailable.</span>
		{:else}
			<span class="text-sc-ink3">{result.coverage}</span>
		{/if}
		{#if wallet}
			<button class="text-sc-accent hover:underline" type="button" on:click={() => showCloses = !showCloses}>
				{active ? 'View strategy closes' : 'View wallet P&L'} →
			</button>
		{/if}
	</div>
	<div class="relative px-1 py-1">
		<div bind:this={container} class="h-[180px] w-full"></div>
		{#if !points.length}
			<div class="absolute inset-0 flex items-center justify-center bg-sc-panel text-xs text-sc-ink3">
				{#if result.closed === 0}No closes in this period.
				{:else if result.measured === 0}No measured closes to plot.
				{:else if result.amount === null}Realized P&amp;L unavailable.
				{:else}Chart and close records are out of sync. Waiting for a refresh.{/if}
			</div>
		{/if}
	</div>
</div>
