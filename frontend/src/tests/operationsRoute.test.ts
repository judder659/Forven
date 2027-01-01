import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import Operations from '../routes/pipeline/+page.svelte';

const api = vi.hoisted(() => ({ getJobs: vi.fn(), getDashboardOverview: vi.fn() }));
vi.mock('$lib/api', () => api);
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/stores', async () => ({
	page: (await import('svelte/store')).readable({ url: new URL('http://localhost/pipeline?tab=pipeline') }),
}));
vi.mock('$lib/stores/processTracker', async () => ({
	activeProcesses: (await import('svelte/store')).readable([]),
}));
vi.mock('$lib/utils/realtime', () => ({ createRealtimeRefresh: () => ({ start: vi.fn(), stop: vi.fn() }) }));

afterEach(() => {
	cleanup();
	vi.resetAllMocks();
});

it('counts a job once as it moves from running to completed during a refresh', async () => {
	const job = { id: 'job-1', strategy_id: 'S00001', type: 'backtest' };
	api.getJobs.mockImplementation(async (status: string) => {
		if (status === 'running') return [{ ...job, status, updated_at: '2026-12-31T16:00:00Z' }];
		if (status === 'succeeded') return [{ ...job, status, updated_at: '2026-12-31T16:01:00Z' }];
		return [];
	});
	api.getDashboardOverview.mockResolvedValue({});
	render(Operations);
	expect(await screen.findByText('0 active or queued')).toBeVisible();
	expect(screen.getAllByText('S00001')).toHaveLength(1);

	api.getJobs.mockRejectedValue(new ApiError(403, 'Private'));
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh processes' }));
	await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Sign in'));
	expect(screen.queryByText('S00001')).toBeNull();
});
