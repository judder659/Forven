import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { ComponentProps } from 'svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { TaskContainer } from '$lib/api/lifecycle';
import { ApiError } from '$lib/api/core';
import TaskPage from '../routes/tasks/[id]/+page.svelte';

const api = vi.hoisted(() => ({ audit: vi.fn(), goto: vi.fn() }));
vi.mock('$lib/api', () => ({ getTaskAudit: api.audit }));
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$app/stores', () => ({
	page: {
		subscribe(callback: (value: { url: URL; params: { id: string } }) => void) {
			const url = new URL('http://localhost/tasks/T12345?returnTo=%2Fagents%3Ftab%3Dtasks%26status%3Dblocked');
			callback({ url, params: { id: 'T12345' } });
			return () => {};
		},
	},
}));

const task: TaskContainer = {
	display_id: 'T12345', id: 12345, title: 'Review frozen evidence', agent_id: '@skeptic', type: 'review_experiment',
	mission_id: 'parent-1', mission_terminal: false, input_data: { mission_id: 'private-child' },
	status: 'mission_pending', pending_call_ids: ['abc123'], cost_status: 'pending', strategy_id: '', audit_log: [],
};

function open(row: TaskContainer) {
	const data = {
		access: { granted: true, api_required: false, operator_required: false, configured: false },
		taskId: 'T12345', task: row, loadError: null, toolCalls: [], auditLog: [], transcript: [],
	} satisfies ComponentProps<typeof TaskPage>['data'];
	return render(TaskPage, { data });
}

beforeEach(() => {
	vi.resetAllMocks();
	vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

it('links the public mission and follows queued, running, parked and settled reviews until completion', async () => {
	api.audit
		.mockResolvedValueOnce({ task: { ...task, status: 'mission_running' } })
		.mockResolvedValueOnce({ task: { ...task, status: 'blocked' } })
		.mockResolvedValueOnce({ task: { ...task, status: 'done', mission_terminal: true, pending_call_ids: [] } });
	open(task);
	expect(screen.getByText('Skeptic')).toBeVisible();
	expect(screen.getByRole('link', { name: 'Open mission' })).toHaveAttribute('href', '/agents?tab=missions&missionId=parent-1');
	expect(screen.getByText('queued')).toBeVisible();
	expect(screen.getByText(/pending receipts in Missions/)).toHaveTextContent('abc123');
	expect(screen.queryByText(/before retrying/)).toBeNull();
	for (const status of ['running', 'blocked', 'done']) {
		await vi.advanceTimersByTimeAsync(7_000);
		expect(screen.getByText(status)).toBeVisible();
	}
	expect(screen.queryByText(/pending receipts in Missions/)).toBeNull();
	await vi.advanceTimersByTimeAsync(30_000);
	expect(api.audit).toHaveBeenCalledTimes(3);
	expect(api.audit).toHaveBeenCalledWith('T12345');
	await fireEvent.click(screen.getByRole('button', { name: /Back/ }));
	expect(api.goto).toHaveBeenCalledWith('/agents?tab=tasks&status=blocked');
});

it('pauses while hidden and refreshes a cancelled review with a pending receipt on return', async () => {
	const visible = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
	try {
		const cancelled = { ...task, mission_terminal: true, status: 'cancelled' };
		api.audit.mockResolvedValueOnce({ task: { ...cancelled, pending_call_ids: [] } });
		open(cancelled);
		visible.mockReturnValue(true);
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(21_000);
		expect(api.audit).not.toHaveBeenCalled();
		visible.mockReturnValue(false);
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.queryByText(/pending receipts in Missions/)).toBeNull();
		await vi.advanceTimersByTimeAsync(21_000);
		expect(api.audit).toHaveBeenCalledTimes(1);
	} finally {
		visible.mockRestore();
	}
});

it('never derives a mission link from private inputs on legacy records', async () => {
	open({ ...task, mission_id: undefined, mission_terminal: undefined, status: 'blocked' });
	expect(screen.getByRole('link', { name: 'Open mission' })).toHaveAttribute('href', '/agents?tab=missions');
	await vi.advanceTimersByTimeAsync(14_000);
	expect(api.audit).not.toHaveBeenCalled();
});

it('keeps the provider receipt guidance for unrelated blocked tasks', async () => {
	open({ ...task, type: 'analysis', agent_id: 'analyst', mission_id: undefined, mission_terminal: undefined, status: 'blocked' });
	expect(screen.queryByRole('link', { name: 'Open mission' })).toBeNull();
	expect(screen.getByText(/before retrying/)).toBeVisible();
	await vi.advanceTimersByTimeAsync(14_000);
	expect(api.audit).not.toHaveBeenCalled();
});

it.each(['pending', 'paused_manual'])('follows an ordinary %s task until it finishes', async (status) => {
	const ordinary = {
		...task, type: 'analysis', agent_id: 'analyst', mission_id: undefined,
		mission_terminal: undefined, pending_call_ids: [], status,
	};
	api.audit
		.mockResolvedValueOnce({ task: { ...ordinary, status: 'running' } })
		.mockResolvedValueOnce({ task: { ...ordinary, status: 'completed' } });
	open(ordinary);
	for (const step of ['running', 'completed']) {
		await vi.advanceTimersByTimeAsync(7_000);
		expect(screen.getByText(step, { selector: '[data-status]' })).toBeVisible();
	}
	await vi.advanceTimersByTimeAsync(7_000);
	expect(api.audit).toHaveBeenCalledTimes(2);
});

it('keeps the last view through a temporary failure and clears it when access is lost', async () => {
	api.audit.mockRejectedValueOnce(new Error('timeout')).mockRejectedValueOnce(new ApiError(403, 'private'));
	open(task);
	await vi.advanceTimersByTimeAsync(7_000);
	expect(screen.getByText(/Showing the last recorded state/)).toBeVisible();
	expect(screen.getByText(task.title)).toBeVisible();
	await vi.advanceTimersByTimeAsync(7_000);
	expect(screen.getByRole('alert')).toHaveTextContent('Sign in');
	expect(screen.queryByText(task.title)).toBeNull();
	expect(screen.queryByText(/abc123/)).toBeNull();
	await vi.advanceTimersByTimeAsync(14_000);
	expect(api.audit).toHaveBeenCalledTimes(2);
});
