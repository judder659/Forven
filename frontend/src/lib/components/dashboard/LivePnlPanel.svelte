<script lang="ts">
	import { CHART_THEME } from '$lib/utils/chartTheme';
	import { onDestroy, onMount } from 'svelte';
	import type { IChartApi, ISeriesApi, UTCTimestamp } from 'lightweight-charts';
	import type { ForvenEquityHistory } from '$lib/api';
	import type { LiveFleet, WalletWindow } from '$lib/api/dashboard';
	import { formatUsd, realizedChart, realizedSummary, type PnlPoint, type PnlRange } from '$lib/utils/liveDashboard';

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
	const utcDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
	const utcStamp = new Intl.DateTimeFormat(undefined, {
		year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'UTC',
	});

	let container: HTMLDivElement;
	let chart: IChartApi | null = null;
	let series: ISeriesApi<'Baseline'> | null = null;
	let observer: ResizeObserver | null = null;
	let disposed = false;
	let failed = false;
	let inspected: number | null = null;
	let keyboardActive = false;
	let previous: PnlPoint[] = [];
	let previousSource = '';

	// Wallet cash flows use UTC calendar days. Closes use rolling windows.
	$: result = realizedSummary(fleet?.realized?.[range]);
	$: active = showCloses ? null : wallet;
	$: amount = active ? active.net : result.amount;
	$: heading = active ? 'Wallet realized P&L' : result.partial ? 'Measured closes only' : 'Closed trade P&L';
	$: points = active
		? active.curve.map(p => ({ timestamp: new Date(p.time).toISOString(), value: p.value }))
		: history ? realizedChart(history, fleet, range) : [];
	$: if (series) render(points, range + heading);
	$: cursor = inspected ?? points.length - 1;
	$: point = points[cursor];
	$: stamp = point ? utcStamp.format(new Date(point.timestamp)) + ' UTC' : '';

	function render(data: PnlPoint[], source: string) {
		if (!series) return;
		// Status ticks can re-emit an identical wallet. Preserve the user's
		// zoom and current selection until the underlying curve changes.
		if (source === previousSource && data.length === previous.length &&
			data.every((p, i) => p.timestamp === previous[i].timestamp && p.value === previous[i].value)) return;
		const inspectedTime = keyboardActive && inspected !== null
			? (previousSource === '' ? data[inspected]?.timestamp : source === previousSource ? previous[inspected]?.timestamp : null)
			: null;
		const nextIndex = inspectedTime ? data.findIndex(p => p.timestamp === inspectedTime) : -1;
		previous = data;
		previousSource = source;
		inspected = nextIndex >= 0 ? nextIndex : null;
		chart?.clearCrosshairPosition();
		series.setData(data.map(p => ({
			time: Math.floor(Date.parse(p.timestamp) / 1000) as UTCTimestamp,
			value: Math.round(p.value * 100) / 100,
		})));
		chart?.timeScale().fitContent();
		if (inspected !== null) inspect(inspected);
	}

	function inspect(index: number) {
		const point = points[index];
		if (!point) return;
		inspected = index;
		if (!series || !chart) return;
		const visible = chart.timeScale().getVisibleLogicalRange();
		if (visible && (index < visible.from || index > visible.to)) chart.timeScale().fitContent();
		chart.setCrosshairPosition(point.value, Math.floor(Date.parse(point.timestamp) / 1000) as UTCTimestamp, series);
	}

	async function setup() {
		const { createChart, ColorType, CrosshairMode, LineType } = await import('lightweight-charts');
		if (disposed || !container) return;
		chart = createChart(container, {
			width: container.clientWidth,
			height: container.clientHeight,
			layout: { background: { type: ColorType.Solid, color: CHART_THEME.background }, textColor: CHART_THEME.text, fontFamily: CHART_THEME.fontFamily, fontSize: 11 },
			grid: { vertLines: { visible: false }, horzLines: { color: CHART_THEME.grid } },
			rightPriceScale: { borderVisible: false, scaleMargins: { top: .14, bottom: .13 } },
			timeScale: { borderColor: CHART_THEME.grid, timeVisible: true, secondsVisible: false },
			crosshair: {
				mode: CrosshairMode.Magnet,
				vertLine: { color: '#7fa0ca', labelVisible: false },
				horzLine: { color: '#536e90', labelVisible: false },
			},
			localization: { priceFormatter: (value: number) => formatUsd(value, true) },
		});
		series = chart.addBaselineSeries({
			baseValue: { type: 'price', price: 0 },
			lineWidth: 2,
			lineType: LineType.WithSteps,
			topLineColor: '#59dabc',
			topFillColor1: 'rgba(68, 217, 180, 0.26)',
			topFillColor2: 'rgba(68, 217, 180, 0.025)',
			bottomLineColor: '#ff91a2',
			bottomFillColor1: 'rgba(255, 124, 150, 0.025)',
			bottomFillColor2: 'rgba(255, 124, 150, 0.24)',
			priceLineVisible: false,
			crosshairMarkerRadius: 4,
		});
		chart.subscribeCrosshairMove(event => {
			if (!keyboardActive) inspected = event.time != null && event.logical != null ? Number(event.logical) : null;
		});
		observer = new ResizeObserver(() => {
			if (chart && container?.clientWidth && container.clientHeight) {
				chart.resize(container.clientWidth, container.clientHeight);
				chart.timeScale().fitContent();
			}
		});
		observer.observe(container);
	}

	onMount(() => { void setup().catch(() => { if (!disposed) failed = true; }); });
	onDestroy(() => {
		disposed = true;
		observer?.disconnect();
		chart?.remove();
		chart = null;
		series = null;
	});
</script>

<div class="performance" data-testid="live-pnl">
	<header>
		<h2>{heading}</h2>
		<div class="period" role="group" aria-label="P&L window">
			{#each RANGES as option (option.key)}
				<button type="button" aria-pressed={range === option.key} on:click={() => range = option.key}>
					{active && option.key === 'all' ? 'All closes' : option.label}
				</button>
			{/each}
		</div>
	</header>
	<div class="headline">
		<strong class:profit={(amount ?? 0) > 0} class:loss={(amount ?? 0) < 0}>
			{formatUsd(amount, true)}
		</strong>
		{#if wallet}
			<button type="button" on:click={() => showCloses = !showCloses}>
				{active ? 'View strategy closes' : 'View wallet P&L'} →
			</button>
		{/if}
	</div>
	<div class="plot">
		<div class="chart" bind:this={container}></div>
		{#if !points.length || failed}
			<div class="empty">
				{#if failed}Chart unavailable.
				{:else if result.closed === 0}No closes in this period.
				{:else if result.measured === 0}No measured closes to plot.
				{:else if result.amount === null}Realized P&amp;L unavailable.
				{:else if !history}Performance history unavailable.
				{:else}Chart and close records are out of sync. Waiting for a refresh.{/if}
			</div>
		{/if}
		{#if point}
			<input type="range" class="sr-only" aria-label={'Inspect ' + heading} min="0" max={points.length - 1} value={cursor}
				aria-valuetext={stamp + ' · ' + formatUsd(point.value, true)}
				on:focus={() => { keyboardActive = true; inspect(cursor); }} on:input={e => inspect(Number(e.currentTarget.value))}
				on:blur={() => { keyboardActive = false; inspected = null; chart?.clearCrosshairPosition(); }} />
			{#if inspected !== null}
				<div class="tooltip" class:right={cursor < points.length / 2}>
					{stamp} <b>{formatUsd(point.value, true)}</b>
				</div>
			{/if}
		{/if}
	</div>
	<footer>
		{#if active}
			<span title="Main wallet perpetual fills, including entry fees and signed funding. Excludes open P&L and transfers.">
				{utcDate.format(active.curve[0].time)} – {utcDate.format(active.curve[active.curve.length - 1].time)}
				{new Date(active.curve[active.curve.length - 1].time).toISOString().slice(11, 16)} UTC
			</span>
			<span>{active.fills} {active.fills === 1 ? 'fill' : 'fills'} · after fees and funding</span>
		{:else if result.partial}
			<span class="warning">{result.coverage}{range !== 'all' ? ' in the last ' + range : ' all time'}. Full strategy net is unavailable.</span>
		{:else if result.closed !== 0}
			<span>{result.coverage}</span>
			{#if amount !== null}<span>After recorded fees and funding</span>{/if}
		{/if}
	</footer>
</div>

<style>
	.performance { height: 100%; min-width: 0; display: flex; flex-direction: column; }
	header, .headline, footer, .period { display: flex; gap: 5px 10px; align-items: center; }
	header, .headline, footer { flex-wrap: wrap; justify-content: space-between; }
	h2 { font-size: 16px; color: #e9f1fe; font-weight: 600; }
	.period { background: #0a121e; border: 1px solid #253146; padding: 3px; gap: 3px; border-radius: 9px; }
	button { color: #8dbfff; font-size: 13px; font-weight: 500; }
	.period button { padding: 4px 11px; color: #a4b5cc; border-radius: 6px; }
	.period button[aria-pressed=true] { color: #e9f1fe; background: #20314a; }
	button:hover { color: #d3e7ff; }
	.headline { margin: 4px 0 8px; }
	strong { font-size: 24px; letter-spacing: -.02em; font-weight: 600; color: #e9f1fe; }
	.profit { color: #59dabc; }
	.loss { color: #ff99a6; }
	.plot { min-width: 0; min-height: 180px; flex: 1; position: relative; }
	.chart, .empty { position: absolute; inset: 0; }
	.empty { display: grid; place-items: center; background: #0d1521; color: #a4b5cc; padding: 12px; text-align: center; border-radius: 8px; }
	.tooltip { position: absolute; top: 6px; left: 6px; pointer-events: none; border: 1px solid #33465f; border-radius: 8px; background: #0c1524eb; padding: 5px 10px; font-size: 12px; }
	.right { left: auto; right: 6px; }
	b { color: #e9f1fe; margin-left: 6px; }
	.plot:focus-within { outline: 2px solid #8dbfff; border-radius: 6px; }
	footer { margin-top: 10px; font-size: 12px; }
	.warning { color: #efbc77; }
	@container account (max-width: 540px) {
		.headline { margin-top: 7px; }
		.period button { padding: 4px 9px; }
		.tooltip { max-width: 80%; }
	}
</style>
