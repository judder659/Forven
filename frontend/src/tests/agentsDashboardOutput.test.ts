import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ActivityRun, AgentFleet, AgentYield, YieldStrategy } from '$lib/api/agentsHub';
import ActivityFeed from '$lib/components/agents/ActivityFeed.svelte';
import ResearchOutput from '$lib/components/agents/ResearchOutput.svelte';
import { candidateSeries, runSeries, sparkPath } from '$lib/utils/agentsHub/output';

afterEach(cleanup);

const fleet = {
	window: '24h', bucket_seconds: 3600, totals: { runs: 6 },
	agents: [
		{ id: 'quant-researcher', name: 'Renamed Quant', window: { buckets: [{ ok: 1, blocked: 0, failed: 1 }, { ok: 2, blocked: 1, failed: 0 }] } },
		{ id: 'brain', name: 'Brain', window: { buckets: [{ ok: 1, blocked: 0, failed: 0 }, { ok: 0, blocked: 0, failed: 0 }] } }
	]
} as AgentFleet;

function strategy(stage: string, created_at: string | null): YieldStrategy {
	return { stage, created_at, id: stage, agent_id: 'quant-researcher', notes: null, model: null, gauntlet_seen: false, status_reason: null };
}
const produced: AgentYield = {
	days: 1, since: '2026-10-01T00:00:00Z', ideas: {}, spend: {},
	strategies: [
		strategy('quick_screen', '2026-10-01 00:15:00'),
		{ ...strategy('archived', '2026-10-01T12:00:00Z'), gauntlet_seen: true },
		strategy('paper', '2026-10-01T19:59:59-04:00'),
		strategy('live_graduated', '2026-10-02T00:00:00Z')
	]
};

describe('Research output', () => {
	it('sums across agents and withholds a sparkline when stops are missing from the buckets', () => {
		expect(runSeries(fleet)).toEqual({ total: 6, points: [3, 3] });
		const stopped = { ...fleet, totals: { ...fleet.totals, runs: 7 } };
		expect(runSeries(stopped)).toEqual({ total: 7, points: [] });
		expect(sparkPath([])).toBe('');
		expect(sparkPath([0, 0])).toBe('M0.0 29.0L100.0 29.0');
	});

	it('groups by creation time including retired candidates and the exact upper bound', () => {
		expect(candidateSeries(produced, 12 * 3600)).toEqual([
			{ total: 4, points: [1, 3] },
			{ total: 3, points: [0, 3] },
			{ total: 2, points: [0, 2] }
		]);
		const missing = { ...produced, strategies: [strategy('paper', null)] };
		expect(candidateSeries(missing, 3600)[2]).toEqual({ total: 1, points: [] });
	});

	it('keeps windows separate, distinguishes unknown counts from zero, and opens each source', async () => {
		const runs = vi.fn(), showYield = vi.fn();
		const view = render(ResearchOutput, { props: { fleet, produced }, events: { runs, yield: showYield } });
		const values = () => Array.from(view.container.querySelectorAll('strong'), el => el.textContent);
		expect(values()).toEqual(['6', '4', '3', '2']);
		await fireEvent.click(view.getByRole('button', { name: /Agent runs/ }));
		await fireEvent.click(view.getByRole('button', { name: /To paper/ }));
		expect(runs).toHaveBeenCalledOnce();
		expect(showYield).toHaveBeenCalledOnce();
		await view.rerender({ produced: { ...produced, days: 7 } });
		expect(values()).toEqual(['6', '—', '—', '—']);
		await view.rerender({ produced: { ...produced, strategies: [] } });
		expect(values()).toEqual(['6', '0', '0', '0']);
	});
});

describe('Network activity', () => {
	const now = Date.parse('2026-10-01T12:00:00Z');
	const run: ActivityRun = {
		id: 8, display_id: 'T00008', type: 'research_comparison', agent_id: 'quant-researcher', title: 'Compare volume',
		status: 'blocked', outcome: 'blocked', started_at: null, completed_at: '2026-10-01T11:52:00Z', strategy_id: null,
		error: 'Waiting for samples', summary: null, cost_usd: null, seconds: 20, tokens: 200, model: ''
	};

	it('links real agent tasks and provides local details for the separate Brain queue', async () => {
		const all = vi.fn();
		const brain: ActivityRun = { ...run, agent_id: 'brain', display_id: 'B00008', type: 'brain_invoke', title: 'Brain cycle', summary: 'Created a study', error: null, outcome: 'ok' };
		const view = render(ActivityFeed, { props: { fleet, now, activity: [run, brain] }, events: { all } });
		const link = view.getByRole('link');
		expect(link).toHaveAttribute('href', '/tasks/T00008?returnTo=%2Fagents');
		expect(link).toHaveTextContent('Renamed Quant blocked · Compare volume');
		expect(link).toHaveTextContent('8m');
		expect(link.title).toContain('Waiting for samples');
		await fireEvent.click(view.container.querySelector('summary')!);
		expect(view.getByText('Created a study')).toBeVisible();
		await fireEvent.click(view.getByRole('button', { name: 'All runs' }));
		expect(all).toHaveBeenCalledOnce();
	});

	it('identifies stale activity and labels reviews without a roster entry', () => {
		const view = render(ActivityFeed, { props: { fleet, now, activity: [{ ...run, agent_id: '@skeptic' }], error: 'Refresh failed' } });
		expect(view.getByRole('link')).toHaveTextContent('Skeptic');
		expect(view.getByRole('status')).toHaveTextContent('Showing earlier activity. Refresh failed');
	});
});
