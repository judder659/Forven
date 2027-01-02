<script lang="ts">
	/**
	 * Results since inception. Scoped to one strategy: its own curve. Across the
	 * desk: a leaderboard by return, and (live) the account equity for all of them.
	 */
	import type { ForvenEquityHistory } from '$lib/api';
	import type { DeskFill, DeskMode } from '$lib/api/desk';
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	import { describeClose } from '$lib/utils/tradingDesk/describe';
	import { dur, fmtDay, fmtPct, fmtUsd, parseTs, toneClass } from '$lib/utils/tradingDesk/format';
	import type { DeskRow } from '$lib/utils/tradingDesk/rows';
	import { closeCoverage } from '$lib/utils/tradingDesk/stats';
	import DeskDailyBars from './DeskDailyBars.svelte';
	import DeskEquityChart from './DeskEquityChart.svelte';
	import PnlCalendar from '../PnlCalendar.svelte';
	import { aggregateFillsByMonth, dateKeyUtc, monthKeyUtc } from '$lib/utils/pnlCalendar';

	export let mode: DeskMode;
	export let rows: DeskRow[] = [];
	export let fills: DeskFill[] = [];
	export let equity: ForvenEquityHistory | null = null;
	export let selectedSid: string | null = null;
	/** True when the blotter is scoped to the selected strategy. */
	export let scoped = false;
	export let scopeLabel = '';
	export let historyNote = '';
	export let now = Date.now();

	$: board = [...rows].sort((a, b) =>
		(b.perf.returnPct ?? -Infinity) - (a.perf.returnPct ?? -Infinity) ||
		(b.perf.total ?? -Infinity) - (a.perf.total ?? -Infinity) || a.sid.localeCompare(b.sid));
	$: focus = scoped ? rows[0] ?? null : null;
	$: focusHistory = focus ? { base: focus.perf.base, curve: focus.perf.curve } : null;

	$: closes = fills.filter((fill) => String(fill.status).toUpperCase() === 'CLOSED');
	$: gap = historyNote || (rows.some((row) => row.stats.historyGap) ? 'Fill history incomplete.' : '');
	$: undated = closes.some((fill) => parseTs(fill.closed_at) === null);
	$: equityIssue = coverageNote(equity) || (closes.some((fill) => measuredNet(fill) === null) ? 'Net unavailable for one or more closes' : '');
	$: closeMix = (() => {
		const counts = new Map<string, { count: number; measured: number; net: number; tone: string }>();
		for (const fill of closes) {
			const why = describeClose({ status: 'CLOSED', close_reason: fill.close_reason, exit_price: fill.exit_price, stop_price: fill.stop_price });
			const entry = counts.get(why.text) ?? { count: 0, measured: 0, net: 0, tone: why.tone };
			entry.count += 1;
			const net = measuredNet(fill);
			if (net !== null) {
				entry.net += net;
				entry.measured += 1;
			}
			counts.set(why.text, entry);
		}
		return [...counts.entries()].sort((a, b) => b[1].count - a[1].count);
	})();
	$: closedTotal = closes.length;

	let dailyView: 'bars' | 'calendar' = 'bars';
	let calendarMonth = monthKeyUtc(now);
	$: todayKey = dateKeyUtc(now);
	$: calendarData = dailyView === 'calendar' && !gap && !undated ? aggregateFillsByMonth(fills, calendarMonth) : null;

	const th = 'sticky top-0 whitespace-nowrap bg-sc-panel px-2.5 py-1.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3';
	const td = 'whitespace-nowrap border-b border-sc-line px-2.5 py-1.5';
</script>

<div class="grid xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]" data-testid="desk-performance">
	<div class="grid min-w-0 content-start gap-2 border-sc-line p-3 xl:border-r">
		<h3 class="text-[13px] font-semibold text-sc-ink">{scoped ? 'This strategy since inception' : 'Since inception, measured returns first'}</h3>
		{#if gap}<p class="text-[12px] text-amber-300">{gap} Results require complete close history.</p>{/if}
		<div class="overflow-x-auto">
			<table class="w-full border-collapse text-[12px]" data-testid="desk-performance-board">
				<thead>
					<tr>
						<th class={`${th} text-left`}>Strategy</th><th class={`${th} text-left`}>Market</th><th class={`${th} text-right`}>Since</th>
						<th class={`${th} text-right`} title="Closed trades net of costs, plus open P&L">All-time P&amp;L</th>
						<th class={`${th} text-right`} title={mode === 'paper' ? 'Of the $10,000 paper book' : 'Of the average capital slice its trades were sized from'}>Return</th>
						{#if mode === 'paper'}<th class={`${th} text-right`} title="Paper book balance, open P&L included">Book</th>{/if}
						<th class={`${th} text-right`}>Open</th>
						<th class={`${th} text-right`}>Trades</th><th class={`${th} text-right`}>Win rate, all closes</th><th class={`${th} text-right`}>Backtest win</th>
						<th class={`${th} text-right`}>Profit factor</th><th class={`${th} text-right`} title={mode === 'paper' ? 'Largest fall from the peak book' : 'Largest fall from the peak, as a percent of the average capital slice'}>Max drawdown</th>
						<th class={`${th} text-right`}>Avg, % of capital</th><th class={`${th} text-right`}>Costs</th><th class={`${th} text-right`}>Best</th><th class={`${th} text-right`}>Worst</th><th class={`${th} text-right`}>Avg hold</th>
					</tr>
				</thead>
				<tbody class="font-plex-mono tabular-nums">
					{#each board as row (row.session.id)}
						{@const stats = row.stats}
						{@const perf = row.perf}
						{@const bt = row.fleet?.backtest_oos}
						<tr class={`hover:bg-sc-hover ${row.sid === selectedSid ? 'bg-[#0f1319]' : ''}`}>
							<td class={`${td} text-left font-sans`}>
								{row.sid}
								{#if stats.coverage}<span class="block text-[11px] text-amber-300">{stats.coverage}</span>{/if}
							</td>
							<td class={`${td} text-left font-sans`}>{row.asset} {row.timeframe}</td>
							<td class={`${td} text-right`}>{fmtDay(perf.since)}</td>
							<td class={`${td} text-right font-medium ${toneClass(perf.total)}`}>{fmtUsd(perf.total, { signed: true })}</td>
							<td class={`${td} text-right ${toneClass(perf.returnPct)}`}>{fmtPct(perf.returnPct, 2)}</td>
							{#if mode === 'paper'}<td class={`${td} text-right`}>{fmtUsd(perf.balance, { digits: 0 })}</td>{/if}
							<td class={`${td} text-right ${row.legs.length ? toneClass(perf.open) : 'text-sc-ink3'}`}>{row.legs.length ? fmtUsd(perf.open, { signed: true }) : '—'}</td>
							<td class={`${td} text-right`}>{stats.historyGap && !stats.n ? '—' : stats.n}{#if stats.failed}<span class="text-sc-ink3">{` +${stats.failed} failed`}</span>{/if}</td>
							<td class={`${td} text-right`}>{perf.winRate !== null ? fmtPct(perf.winRate * 100, 0, false) : '—'}</td>
							<td class={`${td} text-right text-sc-ink3`}>{bt?.win_rate !== null && bt?.win_rate !== undefined ? fmtPct(bt.win_rate * 100, 0, false) : '—'}</td>
							<td class={`${td} text-right`}>{stats.profitFactor !== null ? stats.profitFactor.toFixed(2) : '—'}</td>
							<td class={`${td} text-right`}>{perf.maxDrawdown !== null ? `${fmtUsd(perf.maxDrawdown)}${perf.maxDrawdownPct !== null ? ` · ${fmtPct(perf.maxDrawdownPct, 1, false)}` : ''}` : '—'}</td>
							<td class={`${td} text-right ${toneClass(stats.avgPctOfCapital)}`}>{fmtPct(stats.avgPctOfCapital, 2)}</td>
							<td class={`${td} text-right`}>{fmtUsd(stats.costs)}</td>
							<td class={`${td} text-right text-[#5ccac4]`}>{fmtUsd(stats.best, { signed: true })}</td>
							<td class={`${td} text-right text-[#f2956f]`}>{fmtUsd(stats.worst, { signed: true })}</td>
							<td class={`${td} text-right`}>{stats.avgHoldHours !== null ? dur(stats.avgHoldHours * 3_600_000) : '—'}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
		{#if closedTotal && !gap}
			<h3 class="mt-2 text-[13px] font-semibold text-sc-ink">How trades closed{scopeLabel ? ` · ${scopeLabel}` : ''}</h3>
			<div class="grid gap-1.5">
				{#each closeMix as [text, entry]}
					{@const coverage = closeCoverage(entry.count, entry.measured)}
					<div class="grid grid-cols-[minmax(0,10em)_minmax(0,1fr)_minmax(0,auto)] items-center gap-2.5 text-[12px]">
						<span class={entry.tone === 'stop' ? 'text-[#f2956f]' : 'text-sc-ink2'}>{text}</span>
						<span class="relative h-2 overflow-hidden rounded bg-sc-line2"><i class="absolute inset-y-0 left-0 rounded bg-sc-ink2" style={`width:${(entry.count / closedTotal) * 100}%`}></i></span>
						<span class="text-right font-plex-mono text-sc-ink2">{entry.count} ·
							{#if coverage}<span class="font-sans text-amber-300">{coverage}</span>
							{:else}<span class={toneClass(entry.net)}>{fmtUsd(entry.net, { signed: true })}</span>{/if}
						</span>
					</div>
				{/each}
			</div>
		{/if}
	</div>
	<div class="grid min-w-0 content-start gap-2 p-3">
		{#if focus}
			<h3 class="text-[13px] font-semibold text-sc-ink">{focus.sid} · {mode === 'paper' ? 'book balance since inception' : 'P&L since going live'}</h3>
			{#if focus.stats.coverage}
				<p class="text-[12px] text-amber-300">{focus.stats.coverage}. Curve unavailable.</p>
			{:else}
				<DeskEquityChart
					history={focusHistory}
					label={`${focus.sid} ${mode === 'paper' ? 'book balance' : 'cumulative live P&L'} after each closed trade, ending at now`}
					emptyText="No history for this strategy yet."
					startTitle={mode === 'paper' ? 'Start' : '$0'}
				/>
			{/if}
		{:else if mode === 'live'}
			<h3 class="text-[13px] font-semibold text-sc-ink">Live account equity, all strategies</h3>
			{#if equityIssue}
				<p class="text-[12px] text-amber-300">{equityIssue}. Account curve unavailable.</p>
			{:else}
				<DeskEquityChart history={equity} />
				<p class="text-[11.5px] text-sc-ink3">The whole account after each closed trade. Pick “This strategy” to see one strategy’s own curve.</p>
			{/if}
		{/if}
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h3 class="text-[13px] font-semibold text-sc-ink">
				{dailyView === 'bars' ? 'Realized per day, last 30 days' : 'Daily P&L calendar'}{scopeLabel ? ` · ${scopeLabel}` : ''}
			</h3>
			<div class="flex items-center gap-2">
				<div class="inline-flex overflow-hidden rounded-full border border-sc-line2" role="group" aria-label="Daily P&L view">
					<button
						type="button"
						class={`px-2 py-0.5 text-[11px] ${dailyView === 'bars' ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink3 hover:text-sc-ink2'}`}
						aria-pressed={dailyView === 'bars'}
						on:click={() => (dailyView = 'bars')}
					>Bars</button>
					<button
						type="button"
						class={`px-2 py-0.5 text-[11px] ${dailyView === 'calendar' ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink3 hover:text-sc-ink2'}`}
						aria-pressed={dailyView === 'calendar'}
						on:click={() => (dailyView = 'calendar')}
					>Calendar</button>
				</div>
				{#if dailyView === 'calendar'}
					<a href={`/pnl-calendar?mode=${mode}`} class="text-[11px] text-sc-accent hover:underline">Full view →</a>
				{/if}
			</div>
		</div>
		{#if gap || undated}
			<p class="text-[12px] text-amber-300">Daily results require a complete fill history with close times.</p>
		{:else if dailyView === 'bars'}
			<DeskDailyBars {fills} {now} />
		{:else}
			<PnlCalendar
				month={calendarMonth}
				data={calendarData}
				{todayKey}
				compact={true}
				showSummary={false}
				showWeeks={false}
				selectable={false}
				palette="desk"
				on:monthChange={(e) => (calendarMonth = e.detail)}
			/>
		{/if}
	</div>
</div>
