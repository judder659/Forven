import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import BrainOverviewTab from '$lib/components/brain/BrainOverviewTab.svelte';

const api = vi.hoisted(() => ({ overview: vi.fn(), decision: vi.fn(), run: vi.fn(), toast: vi.fn() }));
vi.mock('$lib/api/brain', () => ({ getBrainOverview: api.overview, getBrainDecision: api.decision, triggerBrainCycle: api.run }));
vi.mock('$lib/stores/processTracker', () => ({ addToast: api.toast }));

function snapshot(id: number) {
	return {
		status: {
			enabled: true, schedules: [],
			last_cycle: { id, outcome_display: 'completed', linked_task_count: 0, situation_summary: 'Context for ' + id },
		},
		memory: { body: 'Private notes', char_count: 13, cap: 2000 },
		stats: { decisions: id }, attention: [], active_tasks: [], activity: [], repeated_failures: [], recent_tasks: [],
	};
}

afterEach(() => { cleanup(); vi.resetAllMocks(); });

it('warns about enabled scheduler failures and ignores disabled failures and completion notes', async () => {
	const data = snapshot(1);
	const schedule = { schedule_type: 'interval', schedule_expr: '300000' };
	api.overview.mockResolvedValue({ ...data, status: { ...data.status, schedules: [
		{ ...schedule, id: 'failure', name: 'Enabled review', enabled: true, last_status: ' ERROR ', last_error: 'Review job in Scheduler.' },
		{ ...schedule, id: 'timeout', name: 'Enabled timeout', enabled: true, last_status: 'timeout' },
		{ ...schedule, id: 'disabled', name: 'Disabled review', enabled: false, last_status: 'failed', last_error: 'Historical failure' },
		{ ...schedule, id: 'success', name: 'Completed review', enabled: true, last_status: 'ok', last_error: '0 eligible of 18 scanned' },
	] } });
	api.decision.mockResolvedValue({ id: 1, linked_tasks: [] });
	render(BrainOverviewTab);
	expect(await screen.findByText('Review job in Scheduler.')).toBeVisible();
	expect(screen.getByText('The last run failed.')).toBeVisible();
	expect(screen.queryByText('Historical failure')).toBeNull();
	expect(screen.queryByText('0 eligible of 18 scanned')).toBeNull();
});

it('discards a late response when Brain has moved on to another decision', async () => {
	let finish!: (value: unknown) => void;
	api.overview.mockResolvedValueOnce(snapshot(3)).mockResolvedValueOnce(snapshot(4));
	api.decision.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
		.mockResolvedValueOnce({ id: 4, linked_tasks: [], action_taken: '{"response":"Current response"}' });
	render(BrainOverviewTab);
	await screen.findByText(/Context for 3/);
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	expect(await screen.findByText('Current response')).toBeVisible();
	finish({ id: 3, linked_tasks: [], action_taken: '{"response":"Superseded"}' });
	await tick();
	expect(screen.queryByText('Superseded')).toBeNull();
	expect(screen.getByRole('link', { name: 'Inspect decision →' })).toHaveAttribute('href', '/brain?tab=decisions&d_id=4');
	expect(screen.getByText('Completed')).toBeVisible();
	expect(api.run).not.toHaveBeenCalled();
});

it('does not attribute unrelated work to a decision and clears sensitive data on access loss', async () => {
	api.overview.mockResolvedValue(snapshot(5));
	api.decision.mockResolvedValueOnce({ id: 9, linked_tasks: [{ id: 1, title: 'Unrelated task' }] })
		.mockRejectedValueOnce(new ApiError(403, 'private'));
	render(BrainOverviewTab);
	await screen.findByText(/Showing the overview only/);
	expect(screen.queryByText('Unrelated task')).toBeNull();
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	expect(await screen.findByRole('alert')).toHaveTextContent('Sign in');
	expect(screen.queryByText('Private notes')).toBeNull();
	expect(screen.queryByText('Run cycle now')).toBeNull();
});

it('keeps task history separate from unfinished work and labels recent failures', async () => {
	const task = (id: number, title: string, status: string) => ({
		id, title, status, agent_id: 'brain', created_at: '2026-01-01T00:00:00Z',
	});
	const active = [
		task(1, 'Running comparison', 'RUNNING'),
		task(2, 'Queued comparison', 'pending'),
		task(3, 'Paused review', 'PAUSED_MANUAL'),
		{ ...task(4, 'Recent failure', 'ERROR'), completed_at: '2026-02-01T00:00:00Z' },
	];
	api.overview.mockResolvedValue({
		...snapshot(5), stats: { decisions: 5, active_tasks: 21 },
		active_tasks: active, recent_tasks: [task(5, 'Archived failure', 'failed')],
	});
	api.decision.mockResolvedValue({ id: 5, linked_tasks: [] });
	render(BrainOverviewTab);
	const work = within(await screen.findByRole('region', { name: 'Brain tasks' }));
	expect(work.getByRole('link', { name: 'Archived failure' })).toBeVisible();

	await fireEvent.click(work.getByRole('button', { name: 'Unfinished & failed' }));
	expect(work.queryByText('Archived failure')).toBeNull();
	expect(work.getByText(/Showing 4 of 21 tasks. Includes failures from the last 24 hours./)).toBeVisible();
	expect(work.getByTitle(/^Failed /)).toBeVisible();
	expect(work.getByRole('link', { name: 'All runs →' })).toHaveAttribute('href', '/agents?tab=tasks');
	await fireEvent.click(work.getByRole('button', { name: 'Running 1' }));
	expect(work.getByRole('link', { name: 'Running comparison' })).toHaveAttribute('href', '/tasks/T00001?returnTo=%2Fbrain');
	expect(work.queryByText('Recent failure')).toBeNull();
});

it('checks the queue after an unconfirmed cycle request and reports access loss', async () => {
	api.overview.mockResolvedValue(snapshot(5));
	api.decision.mockResolvedValue({ id: 5, linked_tasks: [] });
	api.run.mockResolvedValueOnce({ ok: false, task_id: 44, queued: false, already_pending: false })
		.mockRejectedValueOnce(new ApiError(403, 'Access revoked'));
	render(BrainOverviewTab);
	const run = await screen.findByRole('button', { name: 'Run cycle now' });
	await fireEvent.click(run);
	expect(api.toast).toHaveBeenCalledWith(expect.stringContaining('did not confirm the Brain cycle'), 'error');
	expect(api.toast).not.toHaveBeenCalledWith(expect.anything(), 'success');
	expect(api.overview).toHaveBeenCalledTimes(2);
	await waitFor(() => expect(run).toBeEnabled());
	await fireEvent.click(run);
	expect(await screen.findByRole('alert')).toHaveTextContent('Sign in');
	expect(screen.queryByText('Private notes')).toBeNull();
});
