<script lang="ts">
	import { CHART_THEME } from '$lib/utils/chartTheme';
	/**
	 * The selected strategy's market: candles on any timeframe, its fills, the
	 * strategy's own signals, refused entries/exits from the journal, and the open
	 * legs' entry/stop/target lines. The forming candle follows the price stream.
	 */
	import { createEventDispatcher, onDestroy } from 'svelte';
	import { getPaperSessionChart, type OHLCVBar, type TradeMarker } from '$lib/api';
	import type { AssetMarketContext, JournalEvent } from '$lib/api/desk';
	import type { PaperTradingSession } from '$lib/api/paper';
	import type { IndicatorConfig, SignalMarker } from '$lib/stores/chartStore';
	import type { ChartDrawing, ChartDrawingPoint, ChartDrawingTool } from '$lib/components/chart/types';
	import ChartWorkspace from '$lib/components/chart/ChartWorkspace.svelte';
	import RegimeStripe from '$lib/components/regime/RegimeStripe.svelte';
	import { ORDERED_TIMEFRAME_VALUES } from '$lib/config/timeframes';
	import { applyTickToBars } from '$lib/utils/liveBars';
	import { cap1, dur, fmtPct, fmtTime, fmtPx, nextBarClose, parseTs, toneClass } from '$lib/utils/tradingDesk/format';
	import { atr as atrOf, type Leg } from '$lib/utils/tradingDesk/position';
	import DeskIcon from './DeskIcon.svelte';
	import DeskCoin from './DeskCoin.svelte';
	import DeskMarketStrip from './DeskMarketStrip.svelte';

	import type { DeskRow } from '$lib/utils/tradingDesk/rows';

	const dispatch = createEventDispatcher<{ select: string; log: void }>();
	export let rows: DeskRow[] = [];
	export let latest: JournalEvent | undefined = undefined;
	export let session: PaperTradingSession;
	export let name = '';
	export let legs: Leg[] = [];
	export let refusals: JournalEvent[] = [];
	export let market: AssetMarketContext | null = null;
	export let asset = '';
	export let livePrice: number | null = null;
	export let refreshToken = 0;
	export let now = Date.now();
	/** ATR(14) on the strategy's own timeframe, for the ticket's suggested stop. */
	export let atr: number | null = null;

	const palette = {
		up: '#53deb1', down: '#ff8291', volumeUp: 'rgba(83,222,177,0.24)', volumeDown: 'rgba(255,130,145,0.24)',
		grid: CHART_THEME.grid, border: CHART_THEME.border,
	};
	const quickFrames = ['15m', '1h', '4h'];
	const TIMEFRAMES = ORDERED_TIMEFRAME_VALUES.filter((tf) => tf !== '1w');
	const POLL_MS = 15_000;

	let timeframe = session.timeframe || '1h';
	let loadedKey = '';
	let bars: OHLCVBar[] = [];
	let loading = false;
	let loadError: string | null = null;
	let mainIndicators: IndicatorConfig[] = [];
	let subIndicators: IndicatorConfig[] = [];
	let entryMarkers: SignalMarker[] = [];
	let exitMarkers: SignalMarker[] = [];
	let triggerMarkers: SignalMarker[] = [];
	let trailLevels: number[] = [];
	let showLevels = true;
	let showEvents = true;
	let showEma = true;
	let tools = false;
	let showFills = true;
	let showSignals = true;
	let showRefused = true;
	let showIndicators = true;
	let showRegimes = false;
	let activeTool: ChartDrawingTool = 'cursor';
	let drawings: ChartDrawing[] = [];
	let pendingStart: ChartDrawingPoint | null = null;
	let fitContentToken = 0;
	let generation = 0;
	let timer: ReturnType<typeof setInterval> | null = null;
	let lastSessionId = session.id;

	$: if (session.id !== lastSessionId) {
		lastSessionId = session.id;
		timeframe = session.timeframe || '1h';
		atr = null;
		drawings = [];
		pendingStart = null;
		activeTool = 'cursor';
		bars = [];
		fitContentToken += 1;
	}
	$: key = `${session.id}|${timeframe}`;
	$: if (key !== loadedKey) {
		loadedKey = key;
		bars = [];
		mainIndicators = [];
		subIndicators = [];
		entryMarkers = [];
		exitMarkers = [];
		triggerMarkers = [];
		trailLevels = [];
		void load();
	}
	// A fill or manual action elsewhere on the page asks for fresh markers.
	let seenRefresh = refreshToken;
	$: if (refreshToken !== seenRefresh) {
		seenRefresh = refreshToken;
		void load();
	}
	$: if (livePrice !== null && bars.length && session.mode !== 'replay') {
		const next = applyTickToBars(bars, livePrice, Date.now(), timeframe);
		if (next !== bars) bars = next;
	}

	function toSignalMarker(marker: TradeMarker, type: 'entry' | 'exit'): SignalMarker {
		const legacy = marker as TradeMarker & { time?: string };
		return {
			timestamp: legacy.time ?? marker.timestamp,
			price: marker.price,
			type,
			direction: String(marker.direction || 'long').toLowerCase() === 'short' ? 'short' : 'long',
			label: marker.label ?? undefined,
			source: String(marker.marker_kind || 'trade').toLowerCase() === 'signal' ? 'signal' : 'trade',
			...(marker.side ? { side: marker.side } : {}),
			...(marker.shape ? { shape: marker.shape } : {}),
			...(marker.color ? { color: marker.color } : {}),
		};
	}

	async function load(): Promise<void> {
		const thisGeneration = ++generation;
		const sessionId = session.id;
		const tf = timeframe;
		if (!bars.length) loading = true;
		try {
			const bundle = await getPaperSessionChart(sessionId, { limit: 2000, timeframe: tf });
			if (thisGeneration !== generation) return;
			let nextBars = [...(bundle.bars ?? [])];
			if (livePrice !== null && nextBars.length) nextBars = applyTickToBars(nextBars, livePrice, Date.now(), tf);
			bars = nextBars;
			if (tf === (session.timeframe || '1h')) atr = atrOf(nextBars, 14);
			const toConfig = (series: { name: string; panel: string; group?: string; color?: string; data: Array<{ timestamp: string; value: number | null }> }): IndicatorConfig => ({
				id: series.name,
				name: series.name,
				params: {},
				color: series.color || '#aab1bc',
				panel: series.panel === 'main' ? 'main' : 'sub1',
				visible: true,
				...(series.group ? { group: series.group } : {}),
				data: series.data.filter((point) => point.value !== null && point.value !== undefined).map((point) => ({ timestamp: point.timestamp, value: point.value as number })),
			});
			mainIndicators = (bundle.main_indicators ?? []).map(toConfig);
			subIndicators = (bundle.sub_indicators ?? []).map(toConfig);
			entryMarkers = (bundle.entry_markers ?? []).map((marker) => toSignalMarker(marker, 'entry'));
			exitMarkers = (bundle.exit_markers ?? []).map((marker) => toSignalMarker(marker, 'exit'));
			triggerMarkers = [
				...(bundle.trigger_entries ?? []).map((marker) => toSignalMarker(marker, 'entry')),
				...(bundle.trigger_exits ?? []).map((marker) => toSignalMarker(marker, 'exit')),
			];
			trailLevels = (bundle.active_levels?.trail ?? []).map((level) => level.price).filter((price) => Number.isFinite(price));
			loadError = null;
		} catch (error) {
			if (thisGeneration !== generation) return;
			loadError = error instanceof Error ? error.message : 'The chart could not load.';
		} finally {
			if (thisGeneration === generation) loading = false;
		}
	}

	timer = setInterval(() => {
		if (typeof document !== 'undefined' && document.hidden) return;
		void load();
	}, POLL_MS);
	onDestroy(() => {
		if (timer) clearInterval(timer);
		generation += 1;
	});

	$: price = livePrice ?? (Number.isFinite(session.current_price) && session.current_price > 0 ? session.current_price : null);
	$: dayAgo = (() => {
		if (!bars.length) return null;
		const cutoff = parseTs(bars[bars.length - 1].timestamp);
		if (cutoff === null) return null;
		const target = cutoff - 86_400_000;
		for (let i = bars.length - 1; i >= 0; i -= 1) {
			const t = parseTs(bars[i].timestamp);
			if (t !== null && t <= target) return i;
		}
		return null;
	})();
	$: dayBars = dayAgo !== null ? bars.slice(dayAgo + 1) : bars;
	$: change24h = dayAgo !== null && price !== null ? ((price - bars[dayAgo].close) / bars[dayAgo].close) * 100 : null;
	$: high24h = dayBars.length ? Math.max(...dayBars.map((bar) => bar.high)) : null;
	$: low24h = dayBars.length ? Math.min(...dayBars.map((bar) => bar.low)) : null;

	$: priceLines = [
		...legs.flatMap((leg, index) => [
			{ id: `entry-${index}`, price: leg.entry, color: CHART_THEME.accent, title: legs.length > 1 ? `Entry ${leg.side}` : 'Entry', dashed: false },
			...(leg.stop !== null ? [{ id: `stop-${index}`, price: leg.stop, color: '#ff8291', title: 'Stop', dashed: true }] : []),
			...(leg.takeProfit !== null ? [{ id: `tp-${index}`, price: leg.takeProfit, color: '#53deb1', title: 'Target', dashed: true }] : []),
		]),
		...trailLevels.map((level, index) => ({ id: `trail-${index}`, price: level, color: '#e7b24a', title: 'Trail', dashed: true })),
	];
	$: refusedMarkers = showRefused
		? refusals.map((event) => ({
			timestamp: event.first_at ?? event.at,
			label: `Refused${(event.count ?? 1) > 1 ? ` ×${event.count}` : ''}`,
			position: event.kind === 'exit_refused' ? ('aboveBar' as const) : ('belowBar' as const),
		}))
		: [];

	function pickTool(tool: Exclude<ChartDrawingTool, 'cursor'>) {
		activeTool = activeTool === tool ? 'cursor' : tool;
		pendingStart = null;
	}

	function onDrawingPoint(event: CustomEvent<ChartDrawingPoint>) {
		if (activeTool === 'cursor') return;
		const point = event.detail;
		const id = `${activeTool}_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
		if (activeTool === 'horizontalLine') {
			drawings = [...drawings, { id, type: 'horizontalLine', price: point.price, color: '#e7b24a', label: fmtPx(point.price) }];
			return;
		}
		if (!pendingStart) {
			pendingStart = point;
			return;
		}
		drawings = [...drawings, { id, type: 'trendLine', start: pendingStart, end: point, color: CHART_THEME.accent }];
		pendingStart = null;
	}

	function changeTimeframe(tf: string): void {
		timeframe = tf;
		drawings = [];
		pendingStart = null;
		fitContentToken += 1;
	}

	function ema12(candles: OHLCVBar[]): IndicatorConfig {
		let value = candles[0]?.close ?? 0;
		return {
			id: 'desk-ema12', name: 'EMA 12', params: { period: 12 }, color: CHART_THEME.accent,
			panel: 'main', visible: true,
			data: candles.map(({ timestamp, close }) => {
				value += (close - value) * 2 / 13;
				return { timestamp, value };
			}),
		};
	}
	$: overlays = [...(showEma ? [ema12(bars)] : []), ...(showIndicators ? mainIndicators : [])];

	const chip = (on: boolean) =>
		`rounded-md px-2 py-1 text-xs font-medium ${on ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink3'}`;
</script>

<section class="plot flex min-w-0 flex-col overflow-hidden rounded-xl border border-sc-line bg-sc-panel" aria-label="Chart" data-testid="desk-chart">
	<header>
		<div class="instrument">
			<label class="market" title={`${session.symbol} · ${session.strategy_id ?? ''} · ${name}`}>
				<DeskCoin {asset} size={29} />{session.symbol} <DeskIcon name="down" size={14} />
				<select aria-label="Chart strategy" value={session.id} on:change={event => dispatch('select', event.currentTarget.value)}>
					{#each rows as row (row.session.id)}
						<option value={row.session.id}>{row.session.symbol} · {row.sid} · {row.name} · {row.timeframe}</option>
					{/each}
				</select>
			</label>
			<b data-testid="desk-price">{price !== null ? '$'+fmtPx(price) : '—'}</b>
			<span class={toneClass(change24h)}>{fmtPct(change24h)} <span class="text-sc-ink3">24h</span></span>
		</div>
		<div class="frames" role="group" aria-label="Chart timeframe">
			{#each quickFrames as tf}
				<button type="button" aria-pressed={tf === timeframe} on:click={() => changeTimeframe(tf)}>{tf}</button>
			{/each}
			<label class="more" title="All timeframes">
				{#if !quickFrames.includes(timeframe)}{timeframe}{/if}<DeskIcon name="down" size={13} />
				<select aria-label="All timeframes" value={timeframe} on:change={event => changeTimeframe(event.currentTarget.value)}>
					{#each TIMEFRAMES as tf}<option value={tf}>{tf}</option>{/each}
				</select>
			</label>
		</div>
	</header>
	<div class="settings">
		<button type="button" aria-pressed={showEma} on:click={() => showEma = !showEma}><i></i>EMA 12</button>
		<button type="button" aria-pressed={showLevels} on:click={() => showLevels = !showLevels}><DeskIcon name="filter" size={14} /> Levels</button>
		<button type="button" aria-pressed={showEvents} on:click={() => showEvents = !showEvents}><DeskIcon name="pulse" size={14} /> Events</button>
		<button type="button" aria-expanded={tools} on:click={() => { tools = !tools; activeTool = 'cursor'; pendingStart = null; }}>Tools <DeskIcon name="info" size={14} /></button>
	</div>
	{#if tools}
	<div class="text-xs text-sc-ink3">{session.strategy_id ?? name} · {session.timeframe} strategy · {timeframe} closes in {dur(nextBarClose(timeframe, now) - now)}</div>
	<DeskMarketStrip {asset} context={market} {now} />
	<div class="flex flex-wrap items-center gap-3 px-3 pt-2 text-xs text-sc-ink2">
		<span>24h high {fmtPx(high24h)} · low {fmtPx(low24h)}</span>
		<label><input type="checkbox" disabled={!showEvents} bind:checked={showFills} /> Fills</label>
		<label><input type="checkbox" disabled={!showEvents} bind:checked={showSignals} /> Strategy signals</label>
		<label><input type="checkbox" disabled={!showEvents} bind:checked={showRefused} /> Refused</label>
		{#if mainIndicators.length || subIndicators.length}
			<label><input type="checkbox" bind:checked={showIndicators} /> Strategy indicators</label>
		{/if}
	</div>
	<div class="flex flex-wrap items-center gap-1.5 border-b border-sc-line px-3 py-1.5 text-[11.5px] text-sc-ink3">
		<button type="button" class={chip(activeTool === 'horizontalLine')} on:click={() => pickTool('horizontalLine')}>H-line</button>
		<button type="button" class={chip(activeTool === 'trendLine')} on:click={() => pickTool('trendLine')}>Trend</button>
		<button type="button" class={chip(false)} on:click={() => (fitContentToken += 1)}>Reset view</button>
		<button type="button" class={chip(false)} disabled={!drawings.length && !pendingStart} on:click={() => { drawings = []; pendingStart = null; activeTool = 'cursor'; }}>Clear</button>
		<span class="ml-1">
			{#if activeTool === 'horizontalLine'}Click the chart to place a level.
			{:else if activeTool === 'trendLine'}{pendingStart ? 'Click a second point to finish the line.' : 'Click a first point to start a line.'}
			{:else}{drawings.length ? `${drawings.length} drawing${drawings.length === 1 ? '' : 's'} on the chart` : ''}{/if}
		</span>
	</div>
	{/if}
	<div class="relative min-h-[238px] flex-1 sm:min-h-[292px]">
		{#if loading && !bars.length}
			<div class="absolute inset-0 grid place-items-center text-[12px] text-sc-ink3">Loading {session.symbol} {timeframe}…</div>
		{:else if loadError && !bars.length}
			<div class="absolute inset-0 grid place-items-center px-6 text-center text-[12px] text-sc-ink3">The chart could not load: {loadError}</div>
		{:else if bars.length}
			<div class="absolute inset-0">
				<ChartWorkspace
					{palette}
					data={bars}
					entryMarkers={showEvents && showFills ? entryMarkers : []}
					exitMarkers={showEvents && showFills ? exitMarkers : []}
					triggerMarkers={showEvents && showSignals ? triggerMarkers : []}
					refusedMarkers={showEvents ? refusedMarkers : []}
					priceLines={showLevels ? priceLines : []}
					mainIndicators={overlays}
					subIndicators={showIndicators ? subIndicators : []}
					strategyName={session.strategy_id ?? session.strategy_name}
					showStrategyInfo={false}
					autoScroll={true}
					windowSize={76}
					deskStyle
					{drawings}
					{activeTool}
					{fitContentToken}
					on:drawingPoint={onDrawingPoint}
				/>
			</div>
		{:else}
			<div class="absolute inset-0 grid place-items-center text-[12px] text-sc-ink3">No bars for {session.symbol} {timeframe} yet.</div>
		{/if}
	</div>
	<button type="button" class="history" on:click={() => dispatch('log')} title="Open decisions" aria-label="Decisions for {name}">
		<span class="round"><DeskIcon name="clock" size={16}/></span>
		<span class="truncate"><b>{latest ? cap1(latest.kind.replace(/_/g,' ')) : 'Strategy activity'}</b> <span class="text-sc-ink3">· {name}</span></span>
		<small>{latest ? fmtTime(latest.at) : session.timeframe}</small>
		<DeskIcon name="right" size={15}/>
	</button>
	{#if tools}
	<div class="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-sc-line px-3 py-1.5 text-[12px] text-sc-ink2">
		<span class="inline-flex items-center gap-1.5"><i class="inline-block h-2.5 w-2.5 rounded-sm bg-[#e7b24a]"></i>Refused entry or exit</span>
		<span class="inline-flex items-center gap-1.5"><i class="inline-block h-0 w-4 border-t-2 border-sc-accent"></i>Entry</span>
		<span class="inline-flex items-center gap-1.5"><i class="inline-block h-0 w-4 border-t-2 border-dashed border-[#ff8291]"></i>Stop</span>
		<span class="inline-flex items-center gap-1.5"><i class="inline-block h-0 w-4 border-t-2 border-dashed border-[#53deb1]"></i>Target</span>
		<button type="button" class="ml-auto text-sc-ink3 hover:text-sc-ink" on:click={() => (showRegimes = !showRegimes)}>Regimes {showRegimes ? '▾' : '▸'}</button>
	</div>
	{/if}
	{#if showRegimes}
		<div class="border-t border-sc-line bg-sc-bg">
			<RegimeStripe symbol={session.symbol} {timeframe} />
		</div>
	{/if}
</section>

<style>
	.plot {padding:var(--pad);gap:10px}
	header,.instrument,.frames,.settings,.settings button,.market,.more,.history {display:flex;align-items:center}
	header,.instrument,.settings {flex-wrap:wrap;gap:10px}
	header{justify-content:space-between}
	.instrument {gap:13px;font-size:18px;letter-spacing:-.5px}
	.instrument>span {font-size:12px;letter-spacing:0}
	.market,.more {position:relative;cursor:pointer;gap:7px;font-weight:640}
	label:focus-within {outline:2px solid var(--desk-accent)}
	select {position:absolute;inset:0;width:100%;opacity:0;cursor:pointer;background:var(--bg-secondary);font-size:14px}
	.frames {padding:3px;border:1px solid var(--line);border-radius:9px;background:var(--bg-primary);color:var(--muted);font-size:12px;font-weight:600}
	.frames button {padding:5px 13px;border-radius:6px}
	.frames button[aria-pressed=true]{color:white;background:theme('colors.sc.raise')}
	.more{padding:4px}
	.settings{gap:14px;font-size:12px;min-height:23px}
	.settings button{gap:5px;min-height:23px}
	.settings [aria-pressed=false]{color:var(--muted);text-decoration:line-through}
	.settings i {width:16px;height:2px;background:var(--desk-accent)}
	.settings button:last-child{margin-left:auto;color:var(--muted)}
	.history {padding-top:11px;border-top:1px solid var(--line);gap:9px;font-size:13px;min-width:0;text-align:left}
	.history small {margin-left:auto;white-space:nowrap;font-size:12px;color:var(--muted)}
	.round {display:grid;place-items:center;border-radius:50%;width:25px;height:25px;flex-shrink:0;background:#ffffff0e;color:var(--desk-accent)}
	@container (max-width:620px){.instrument{font-size:15px;gap:7px}.frames button{padding:4px 10px}.settings{gap:9px}.plot{padding:12px}}
</style>
