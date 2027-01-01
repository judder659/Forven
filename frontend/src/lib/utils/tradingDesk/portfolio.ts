import type { ForvenRiskStatus } from '$lib/api';
import { num } from './format';
import { legAsset, type Leg, type LegMath } from './position';
import { reconciliationWarning } from './reconciliation';
import type { DeskRow } from './rows';

function incompletePosition({ session, legs }: DeskRow): boolean {
	const raw = session.positions ?? [];
	const primaryInList = raw.some(p => p.id && p.id === session.position?.id);
	const expected = raw.length + (session.position && !primaryInList ? 1 : 0);
	return legs.length !== expected || !!reconciliationWarning(session);
}

export function riskToStop(leg: Leg, math: LegMath | null): number | null {
	if (!math || leg.stop === null || leg.stop <= 0 || leg.pendingOpen || leg.entryUnconfirmed || leg.pendingClose) return null;
	const downside = leg.side === 'long' ? math.mark - leg.stop : leg.stop - math.mark;
	return Math.max(0, downside * leg.size);
}

/** Strategy records only. A recorded stop is not proof of an exchange order. */
export function exposureOf(rows: DeskRow[]) {
	let long = 0, short = 0, stops = 0, count = 0, toStops = 0;
	const assets = new Map<string, number>();
	for (const row of rows) {
		const { legs, legMath } = row;
		if (incompletePosition(row)) return null;
		for (const [i, leg] of legs.entries()) {
			const math = legMath[i];
			if (!math || !Number.isFinite(math.notional) || math.notional <= 0) return null;
			const sign = leg.side === 'long' ? 1 : -1;
			const asset = legAsset(leg, row.asset);
			assets.set(asset, (assets.get(asset) ?? 0) + sign * math.notional);
			if (sign > 0) long += math.notional;
			else short += math.notional;
			count++;
			const risk = riskToStop(leg, math);
			if (risk !== null) {
				stops++;
				toStops += risk;
			}
		}
	}
	return { long, short, gross: long + short, net: long - short, count, stops, assets, toStops: stops === count ? toStops : null };
}

export function liveBudget(risk: ForvenRiskStatus | null) {
	const budget = risk?.portfolio_budget_live;
	const pool = budget?.shared_pool;
	const shared = pool?.active === true || budget?.allocator === 'pool';
	const unavailable = budget?.available === false || budget?.equity_available === false
		|| (shared && (!pool?.active || !!pool.stress_error));
	const used = unavailable ? null : num(shared ? pool?.normal_risk_used_usd : budget?.total_open_risk_usd);
	const limit = unavailable ? null : num(shared ? pool?.total_risk_limit_usd : budget?.total_open_risk_limit_usd);
	return { used, limit, shared, percent: used !== null && limit !== null && limit > 0 ? used / limit * 100 : null };
}

export const metrics = {
	total: 'Total P&L', open: 'Open P&L', win: 'Win rate', trades: 'Trades', factor: 'Profit factor', drawdown: 'Max DD',
};
export type Metric = keyof typeof metrics;

export function strategyValue(row: DeskRow, metric: Metric): number | null {
	const { perf, stats } = row.display ?? row;
	const uncertain = row.openPnl === null || incompletePosition(row);
	if (metric === 'open') return !row.legs.length || uncertain ? null : row.openPnl;
	if (row.stats.historyGap) return null;
	if (metric === 'trades') return row.stats.n;
	if (row.stats.coverage && !row.display) return null;
	switch (metric) {
		case 'total': return uncertain ? null : perf.total;
		case 'win': return perf.winRate;
		case 'factor': return stats.profitFactor;
		case 'drawdown': return uncertain ? null : perf.maxDrawdown;
	}
}

export function rankedRows(
	rows: DeskRow[], metric: Metric | '', descending: boolean,
): DeskRow[] {
	if (!metric) return rows;
	return [...rows].sort((a, b) => {
		const left = strategyValue(a, metric);
		const right = strategyValue(b, metric);
		if (left == null || right == null) return Number(left == null) - Number(right == null);
		return descending ? right - left : left - right;
	});
}

/** Combined realized net for currently tracked strategies, ordered by close time. */
export function realizedCurve(rows: DeskRow[]): Array<{time: number; value: number}> {
	// Fills are keyed by strategy, so two sessions with the same strategy share a timeline.
	const strategies = [...new Map(rows.map(row => [row.sid, row])).values()];
	if (rows.some(row => row.stats.net === null || row.stats.timeline.some(point => !point.time))) return [];
	const changes = strategies.flatMap(({stats}) => stats.timeline.map(({time, cum}, i) => ({
		time, value: cum - (stats.timeline[i - 1]?.cum ?? 0),
	}))).sort((a, b) => a.time - b.time);
	if (!changes.length) return [];
	const start = Math.min(changes[0].time - 1000, ...rows.map(row => row.perf.since ?? Infinity));
	let value = 0;
	return [{ time: start, value }, ...changes.map(point => {
		value += point.value;
		return {time: point.time, value};
	})];
}
