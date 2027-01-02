import type { AgentFleet, AgentYield } from '$lib/api/agentsHub';
import { parseUtc } from '$lib/utils/forge/time';
import { furthestReach } from './yield';

export interface OutputSeries {
	total: number;
	points: number[];
}

/** The API includes stopped runs in the count but cannot locate them in time. */
export function runSeries(fleet: AgentFleet): OutputSeries {
	const total = fleet.totals.runs;
	const points: number[] = [];
	for (const agent of fleet.agents) {
		agent.window.buckets.forEach(({ ok, failed, blocked }, i) => {
			points[i] = (points[i] ?? 0) + ok + failed + blocked;
		});
	}
	return { total, points: points.reduce((sum, value) => sum + value, 0) === total ? points : [] };
}

/** Each bucket represents the creation time of the cohort, even after later promotion or retirement. */
export function candidateSeries(data: AgentYield, bucketSeconds: number): OutputSeries[] {
	const start = parseUtc(data.since);
	const bucketMs = bucketSeconds * 1000;
	const count = bucketMs > 0 ? Math.round(data.days * 86_400_000 / bucketMs) : 0;
	const result = Array.from({ length: 3 }, () => ({
		total: 0,
		points: Array<number>(count).fill(0)
	}));
	for (const strategy of data.strategies) {
		const at = parseUtc(strategy.created_at);
		const position = at !== null && start !== null ? (at - start) / bucketMs : -1;
		const reach = furthestReach(strategy);
		const reached = reach === 'quick_screen' ? 1 : reach === 'gauntlet' ? 2 : 3;
		for (const series of result.slice(0, reached)) {
			series.total += 1;
			if (position < 0 || position > count || !series.points.length) {
				series.points = [];
			} else {
				series.points[Math.min(count - 1, Math.floor(position))] += 1;
			}
		}
	}
	return result;
}

export function sparkPath(points: number[]): string {
	if (points.length < 2) return '';
	const high = Math.max(1, ...points);
	return points.map((value, i) => {
		const x = 100 * i / (points.length - 1);
		const y = 29 - 24 * value / high;
		return (i ? 'L' : 'M') + x.toFixed(1) + ' ' + y.toFixed(1);
	}).join('');
}
