import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { ActivityRun, AgentYield } from '$lib/api/agentsHub';
import ResearchWork from '$lib/components/agents/missions/ResearchWork.svelte';

afterEach(cleanup);

const now = Date.parse('2026-12-01T15:30:00Z');
const task = {
	id: 5, display_id: 'T00005', title: 'Check the comparison', type: 'research_comparison',
	strategy_id: null, started_at: '2026-12-01 15:24:00',
};
const fleet = {
	agents: [{ id: 'quant-researcher', name: 'Mira', running: [task] }],
	run_counts: { '@skeptic': { running: 1, blocked: 0, failed: 0 } },
};
const run: ActivityRun = {
	...task, agent_id: 'quant-researcher', outcome: 'blocked', status: 'blocked',
	completed_at: '2026-12-01 15:29:00', seconds: 300, tokens: 20, cost_usd: null,
	model: '', error: 'Too few samples', summary: null,
};
const brain: ActivityRun = {
	...run, type: 'brain_invoke', display_id: 'B00005', title: 'Brain cycle', agent_id: 'brain',
	summary: 'Choosing a new control', outcome: 'ok', error: null, status: 'done',
};
const produced: AgentYield = {
	days: 7, since: '2026-11-24 15:30:00', ideas: {}, spend: {},
	strategies: ['archived', 'paper'].map((stage, i) => ({
		id: 'S0000' + (i + 1), stage, created_at: '2026-12-01 14:45:00', agent_id: 'quant-researcher',
		gauntlet_seen: false, model: null, notes: null, status_reason: i === 0 ? 'untestable:missing_data' : null,
	})),
};

describe('Mission team activity and strategy output', () => {
	it('reconciles a task across refreshes and keeps Brain cycles and reviews separate', async () => {
		const view = render(ResearchWork, { props: { now, fleet, activity: [brain, run], produced: null } });
		expect(view.getByRole('link', { name: /Mira Blocked/ })).toHaveAttribute('href', '/tasks/T00005?returnTo=%2Fagents%3Ftab%3Dmissions');
		expect(view.getByText('Too few samples')).toBeVisible();
		expect(view.getAllByText(task.title)).toHaveLength(1);
		expect(view.getByRole('link', { name: /Choosing a new control/ })).toHaveAttribute('href', '/brain?tab=decisions');
		expect(view.getByRole('link', { name: /Skeptic/ })).toHaveAttribute('href', '/agents?tab=tasks&agent=%40skeptic');

		await view.rerender({ activity: [brain, { ...run, completed_at: '2026-12-01 15:15:00' }] });
		expect(view.getByRole('link', { name: /Mira Running/ })).toHaveTextContent('6m');
		expect(view.queryByText('Too few samples')).toBeNull();
		await fireEvent.change(view.getByLabelText('Filter activity by agent'), { target: { value: 'brain' } });
		expect(view.queryByText(task.title)).toBeNull();
		expect(view.getByText('Choosing a new control')).toBeVisible();
	});

	it('links actual strategies, distinguishes missing data and shows the reported time window', async () => {
		const view = render(ResearchWork, { props: { now, fleet, activity: [], produced } });
		expect(view.getByText('2 created by agents · last 7 days')).toBeVisible();
		expect(view.getByRole('link', { name: /S00001/ })).toHaveTextContent('Mira · Untestable · missing data');
		expect(view.getByRole('link', { name: /S00002/ })).toHaveAttribute('href', '/lab/strategy/S00002');
		await fireEvent.change(view.getByLabelText('Filter strategies by current stage'), { target: { value: 'paper' } });
		expect(view.queryByText('S00001')).toBeNull();
		await view.rerender({ produced: null, yieldError: 'Failed' });
		expect(view.getByText('Strategy results are unavailable.')).toBeVisible();
		expect(view.queryByText('S00002')).toBeNull();
	});
});
