/** Trade statistics and the forward-vs-backtest verdict for the trading desk. */
import type { FleetBacktestOos, LiveFleetStrategy } from '$lib/api/dashboard';
import type { DeskFill, DeskMode } from '$lib/api/desk';
import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
import { fmtPct, fmtUsd, num, parseTs } from './format';

export function mean(values: number[]): number | null {
	return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
}

export function median(values: number[]): number | null {
	if (!values.length) return null;
	const sorted = [...values].sort((a, b) => a - b);
	const mid = sorted.length >> 1;
	return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function choose(n: number, k: number): number {
	let result = 1;
	for (let i = 1; i <= k; i += 1) result = (result * (n - k + i)) / i;
	return result;
}

/** P(X <= k) for X ~ Binomial(n, p). */
export function binomCdf(k: number, n: number, p: number): number {
	let total = 0;
	for (let i = 0; i <= k; i += 1) total += choose(n, i) * p ** i * (1 - p) ** (n - i);
	return Math.min(1, total);
}

/** P(X <= k) for X ~ Poisson(lambda). */
export function poissonCdf(k: number, lambda: number): number {
	let total = 0;
	let term = Math.exp(-lambda);
	for (let i = 0; i <= k; i += 1) {
		if (i > 0) term *= lambda / i;
		total += term;
	}
	return Math.min(1, total);
}

export interface TradeStats {
	/** All loaded closed trades, including unmeasured ones, oldest first. */
	closed: DeskFill[];
	n: number;
	wins: number;
	losses: number;
	net: number | null;
	/** A subtotal can only be displayed with its measurement coverage. */
	measuredNet: number | null;
	measuredCount: number;
	coverage: string;
	/** A capped, unavailable or inconsistent feed also invalidates per-day groupings. */
	historyGap: boolean;
	profitFactor: number | null;
	/** Mean net P&L per trade as a percent of the capital it was sized from. */
	avgPctOfCapital: number | null;
	avgHoldHours: number | null;
	costs: number | null;
	best: number | null;
	worst: number | null;
	failed: number;
	/** Cumulative net P&L after each closed trade, starting at 0. */
	cumulative: number[];
	/** Cumulative net P&L after each closed trade, with the close time. */
	timeline: Array<{ time: number; cum: number }>;
	/** Closed trades that recorded the capital slice they were sized from, and those slices summed. */
	sliced: number;
	sliceSum: number;
	/** The earliest entry among fills that did not fail. */
	firstOpened: number | null;
}

export function closeCoverage(closed: number, measured: number): string {
	return coverageNote({ measured_count: measured, incomplete_count: closed - measured });
}

const gapLabels = {
	carried: 'Residual carried forward without an exit fill',
	unresolved_fill: 'Fill unconfirmed',
	exit_order: 'Exit order ID missing',
	account: 'Wallet confirmation incomplete',
	netted_costs: 'Shared fills or funding unverified',
	costs: 'Costs unverified',
};

export function netGapLabel(fill: DeskFill): string {
	return fill.net_gap && gapLabels[fill.net_gap] || 'Net unavailable';
}

/** Separate, disjoint samples. Neither subtotal is a lifetime result. */
export function closeBreakdown(stats: TradeStats): { amounts: string; reason: string } | null {
	if (stats.historyGap || !stats.coverage) return null;
	const gaps = stats.closed.filter(fill => measuredNet(fill) === null);
	if (!gaps.some(fill => fill.net_gap)) return null;
	const gross = gaps.flatMap(fill => {
		const value = fill.recorded_fill_pnl_usd;
		return typeof value === 'number' && Number.isFinite(value) ? [value] : [];
	});
	const parts = [];
	if (stats.measuredNet !== null) {
		parts.push(`Net ${fmtUsd(stats.measuredNet, { signed: true })} (${stats.measuredCount}/${stats.n})`);
	}
	if (gross.length) {
		parts.push(`Gross ${fmtUsd(gross.reduce((sum, value) => sum + value, 0), { signed: true })} (${gross.length}/${stats.n})`);
	}
	return { amounts: parts.join(' · '), reason: [...new Set(gaps.map(netGapLabel))].join(' · ') };
}

/** A partial sample cannot support a lifetime result or a performance verdict. */
function withholdResults(stats: TradeStats, coverage: string): TradeStats {
	return {
		...stats, coverage, net: null, costs: null, profitFactor: null, avgPctOfCapital: null,
		best: null, worst: null, cumulative: [], timeline: [],
	};
}

export type FillHistory = 'loading' | 'unavailable' | 'truncated' | 'complete';

/** The fleet counts all closes. The fills feed may be capped or one refresh behind it. */
export function checkHistory(
	stats: TradeStats, trades?: LiveFleetStrategy['trades'], history: FillHistory = 'complete',
): TradeStats {
	const scoreCount = num(trades?.closed);
	const scoreNote = coverageNote(trades);
	const missingScore = scoreCount !== null && scoreCount > 0 && measuredNet(trades) === null;
	const mismatch = (scoreCount !== null && scoreCount !== stats.n) ||
		(trades?.measured_count != null && trades.measured_count !== stats.measuredCount);
	const capped = history === 'truncated' && scoreCount === null;
	const unavailable = history === 'loading' || history === 'unavailable';
	if (!unavailable && !mismatch && !capped && (stats.net === null || (!scoreNote && !missingScore))) {
		return stats;
	}
	const note = scoreNote || (missingScore ? 'Net unavailable' : history === 'loading' ? 'Loading fills'
		: history === 'unavailable' ? 'Fill history unavailable' : 'Fill history incomplete');
	return withholdResults({
		...stats, n: Math.max(stats.n, scoreCount ?? 0), measuredNet: null, avgHoldHours: null, historyGap: true,
	}, note);
}

export function statsFor(fills: DeskFill[]): TradeStats {
	const closed = fills
		.filter((fill) => String(fill.status).toUpperCase() === 'CLOSED')
		.sort((a, b) => (parseTs(a.closed_at) ?? 0) - (parseTs(b.closed_at) ?? 0));
	const values = closed.map(measuredNet);
	const measuredCount = values.filter(value => value !== null).length;
	const coverage = closeCoverage(closed.length, measuredCount);
	const opens = fills
		.filter((fill) => String(fill.status).toUpperCase() !== 'FAILED')
		.map((fill) => parseTs(fill.opened_at))
		.filter((value): value is number => value !== null);
	const metrics = closeMetrics(closed, values);
	const stats = {
		...metrics, closed, measuredCount, coverage, historyGap: false,
		measuredNet: measuredCount ? metrics.net : null,
		failed: fills.filter((fill) => String(fill.status).toUpperCase() === 'FAILED').length,
		firstOpened: opens.length ? Math.min(...opens) : null,
	};
	return coverage ? withholdResults(stats, coverage) : stats;
}

/** Shared arithmetic only. Evidence and verdicts always use the original fills. */
function closeMetrics(closed: DeskFill[], values: (number | null)[]) {
	const nets = values.filter((value): value is number => value !== null);
	const gains = nets.filter((v) => v > 0);
	const losses = nets.filter((v) => v < 0);
	const grossProfit = gains.reduce((a, b) => a + b, 0);
	const grossLoss = losses.reduce((a, b) => a + b, 0);
	const pctOfCapital = closed.flatMap((fill, index) => {
		const slice = num(fill.slice_usd);
		const net = values[index];
		return net !== null && slice !== null && slice > 0 ? [(net / slice) * 100] : [];
	});
	const holds = closed
		.map((fill) => {
			const opened = parseTs(fill.opened_at);
			const shut = parseTs(fill.closed_at);
			return opened !== null && shut !== null ? (shut - opened) / 3_600_000 : null;
		})
		.filter((value): value is number => value !== null);
	const cumulative = [0];
	for (const value of nets) cumulative.push(cumulative[cumulative.length - 1] + value);
	const timeline = nets.length !== closed.length ? [] : closed.map((fill, index) => ({ time: parseTs(fill.closed_at) ?? 0, cum: cumulative[index + 1] }));
	const costs = closed.map((fill) => num(fill.costs_usd));
	const slices = closed.map((fill) => num(fill.slice_usd) ?? 0).filter((slice) => slice > 0);
	return {
		n: closed.length,
		wins: gains.length,
		losses: losses.length,
		net: grossProfit + grossLoss,
		profitFactor: grossLoss < 0 ? grossProfit / Math.abs(grossLoss) : null,
		avgPctOfCapital: mean(pctOfCapital),
		avgHoldHours: mean(holds),
		costs: costs.every((cost) => cost !== null) ? costs.reduce((sum, cost) => sum + cost, 0) : null,
		best: nets.length ? Math.max(...nets) : null,
		worst: nets.length ? Math.min(...nets) : null,
		cumulative,
		timeline,
		sliced: slices.length,
		sliceSum: slices.reduce((sum, slice) => sum + slice, 0),
	};
}

/** Live strategy display only. A verified result always supersedes a reconstruction. */
export function reconstructedStats(stats: TradeStats) {
	if (!stats.coverage || stats.historyGap) return null;
	const sample: { fill: DeskFill; time: number; net: number }[] = [];
	let estimated = 0;
	for (const fill of stats.closed) {
		const net = measuredNet(fill);
		if (net !== null) {
			sample.push({ fill, time: parseTs(fill.closed_at) ?? 0, net });
			continue;
		}
		const est = fill.reconstruction;
		if (fill.measurement_status !== 'unavailable' || !est || !Number.isFinite(est.estimated_pnl_usd)
			|| !(est.exit_time_ms > 0) || !Number.isFinite(new Date(est.exit_time_ms).getTime())) continue;
		sample.push({
			fill: { ...fill, closed_at: new Date(est.exit_time_ms).toISOString(), costs_usd: est.fees_usd - est.funding_credit_usd },
			time: est.exit_time_ms, net: est.estimated_pnl_usd,
		});
		estimated++;
	}
	if (!estimated) return null;
	sample.sort((a, b) => a.time - b.time);
	const missing = stats.n - sample.length;
	return {
		estimated, missing,
		label: [stats.measuredCount && `${stats.measuredCount} verified`, `${estimated} estimated`, missing && `${missing} missing`].filter(Boolean).join(' · '),
		stats: {
			...closeMetrics(sample.map(item => item.fill), sample.map(item => item.net)),
			firstOpened: stats.firstOpened,
		},
	};
}

export type Severity = 'fail' | 'caution' | 'info';

export interface Expectation {
	backtest: FleetBacktestOos;
	months: number | null;
	/** Backtest trades per month. */
	rate: number;
	expectedTrades: number | null;
	n: number;
	wins: number;
	expectedWins: number | null;
	/** Chance of this few wins or fewer if the backtest win rate held. */
	pWins: number | null;
	/** Chance of this few trades or fewer at the backtest's pace. */
	pFewerTrades: number | null;
	slow: boolean;
	headline: string;
	verdict: string;
	pill: { tone: 'ok' | 'caution' | 'fail' | 'idle'; text: string };
	flag: Severity | null;
	odds: number | null;
	oddsText: string;
}

const MONTH_MS = 30.44 * 86_400_000;
/** Below ten trades, only a run this unlikely by chance is raised on the desk. */
const SMALL_SAMPLE_FLAG_P = 0.01;

/**
 * Compare forward results with the out-of-sample backtest. Small samples never
 * convict: under ten trades the verdict says so and reports the odds instead.
 */
export function expectation(input: {
	backtest: FleetBacktestOos | null | undefined;
	stats: TradeStats;
	since: number | null;
	now: number;
	refusedEntries?: number;
	mode: DeskMode;
}): Expectation | null {
	const bt = input.backtest;
	const btTrades = num(bt?.total_trades);
	const btMonths = num(bt?.backtest_months);
	if (!bt || !btTrades || !btMonths || input.stats.net === null) return null;
	const noun = input.mode === 'live' ? 'live' : 'paper';
	const months = input.since !== null ? Math.max(0, (input.now - input.since) / MONTH_MS) : null;
	const rate = btTrades / btMonths;
	const expectedTrades = months !== null ? rate * months : null;
	const { n, wins } = input.stats;
	const pFewerTrades = expectedTrades !== null && n < expectedTrades ? poissonCdf(n, expectedTrades) : null;
	const slow = pFewerTrades !== null && pFewerTrades < 0.05;
	const base = {
		backtest: bt,
		months,
		rate,
		expectedTrades,
		n,
		wins,
		pFewerTrades,
		slow,
	};
	const slowText = slow && months
		? ` It also trades far less often than the backtest: ${n} trades where about ${Math.round(expectedTrades ?? 0)} were expected by now (${(n / months).toFixed(1)} a month against ${rate.toFixed(1)}). Refused entries explain part of a gap like this; check Why.`
		: '';

	if (n === 0) {
		const refused = input.refusedEntries ?? 0;
		return {
			...base,
			expectedWins: null,
			pWins: null,
			headline: `no ${noun} trades yet`,
			verdict: `No closed ${noun} trades in ${months !== null ? months.toFixed(1) : '—'} months. The backtest trades about ${rate.toFixed(1)} times a month, so about ${Math.round(expectedTrades ?? 0)} were expected by now.${refused ? ` ${refused} entries were refused in the last 30 days (see Why).` : ''}`,
			pill: { tone: pFewerTrades !== null && pFewerTrades < 0.01 ? 'caution' : 'idle', text: `No ${noun} trades` },
			flag: null,
			odds: expectedTrades !== null ? poissonCdf(0, expectedTrades) : null,
			oddsText: expectedTrades !== null ? `Chance of zero trades by now at the backtest's pace: ${formatOdds(poissonCdf(0, expectedTrades))}` : '',
		};
	}

	const winRate = num(bt.win_rate);
	if (winRate === null || winRate < 0 || winRate > 1) return null;
	const expectedWins = n * winRate;
	const pWins = binomCdf(wins, n, winRate);
	const small = n < 10;
	const worse = wins < expectedWins;
	const oddsText = `Chance of this few wins or fewer if the backtest's win rate held: ${formatOdds(pWins)}`;
	if (!worse) {
		return {
			...base,
			expectedWins,
			pWins,
			headline: slow ? 'trading far less than the backtest' : 'tracking the backtest',
			verdict: `${wins} win${wins === 1 ? '' : 's'} in ${n} ${noun} trades, about ${expectedWins.toFixed(1)} expected from the backtest's ${fmtPct(winRate * 100, 0, false)} win rate, so the wins are in line so far.${slowText}`,
			pill: slow ? { tone: 'caution', text: 'Trading less than expected' } : { tone: 'ok', text: small ? 'On track, small sample' : 'On track' },
			flag: null,
			odds: pWins,
			oddsText,
		};
	}
	if (small) {
		// Under ten trades a short losing run is normal, so the desk only raises
		// one that chance explains less than 1% of the time. The strategy's own
		// pill still says how it is tracking.
		const farBehind = pWins < SMALL_SAMPLE_FLAG_P;
		return {
			...base,
			expectedWins,
			pWins,
			headline: farBehind
				? 'far behind the backtest on few trades'
				: pWins < 0.1 ? 'unlucky so far, too early to judge' : 'behind the backtest, too early to judge',
			verdict: `Too early to judge: ${n} closed trades. ${wins} win${wins === 1 ? '' : 's'} where the backtest predicts about ${expectedWins.toFixed(1)}. A run this poor or worse happens about ${fmtPct(pWins * 100, 0, false)} of the time by chance.${slowText}`,
			pill: slow ? { tone: 'caution', text: 'Trading less than expected' } : { tone: pWins < 0.1 ? 'caution' : 'idle', text: 'Too early to judge' },
			flag: farBehind ? 'info' : null,
			odds: pWins,
			oddsText,
		};
	}
	return {
		...base,
		expectedWins,
		pWins,
		headline: pWins < 0.05 ? 'significantly worse than the backtest' : 'behind the backtest',
		verdict: `${wins} wins in ${n} trades against about ${expectedWins.toFixed(1)} expected. A result this poor happens ${fmtPct(pWins * 100, 1, false)} of the time by chance${pWins < 0.05 ? ', so the edge may not be holding' : ''}.${slowText}`,
		pill: { tone: pWins < 0.05 ? 'fail' : 'caution', text: pWins < 0.05 ? 'Diverging' : 'Behind' },
		flag: pWins < 0.05 ? 'caution' : pWins < 0.1 ? 'info' : null,
		odds: pWins,
		oddsText,
	};
}

function formatOdds(p: number): string {
	return p < 0.001 ? 'under 0.1%' : fmtPct(p * 100, 1, false);
}
