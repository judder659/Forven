import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import ReplayPanel from '$lib/components/portfolio/ReplayPanel.svelte';

const api = vi.hoisted(() => ({
	listReplays: vi.fn(), getComparison: vi.fn(), startReplay: vi.fn(),
	getPoolExample: vi.fn(), getJob: vi.fn(), goto: vi.fn()
}));
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$lib/api/backtesting', () => ({ getJob: api.getJob, cancelJob: vi.fn() }));
vi.mock('$lib/api/pool', () => ({ getPoolExample: api.getPoolExample }));
vi.mock('$lib/api/portfolio', async (original) => ({
	...await original<typeof import('$lib/api/portfolio')>(),
	listTrials: async () => ({ items: [] }),
	listReplays: api.listReplays, getComparison: api.getComparison, startReplay: api.startReplay
}));

const flush = () => vi.advanceTimersByTimeAsync(0);
const idle = { items: [], jobs: [] };
const active = { id: 'other', status: 'running' };

beforeEach(() => {
	vi.useFakeTimers();
	vi.resetAllMocks();
	api.listReplays.mockResolvedValue(idle);
	api.goto.mockResolvedValue(undefined);
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

it('keeps every launch blocked through discovery, an existing job and navigation', async () => {
	let release!: () => void;
	let navigated!: () => void;
	api.listReplays.mockReturnValueOnce(new Promise(resolve => {
		release = () => resolve({ items: [{ run_id: 'older' }], jobs: [active] });
	}));
	api.getJob.mockResolvedValueOnce({ ...active, status: 'succeeded', result_id: 'finished' });
	api.goto.mockReturnValueOnce(new Promise<void>(resolve => { navigated = resolve; }));
	const panel = render(ReplayPanel, { runId: '' });
	await fireEvent.change(panel.getByLabelText('Simulation file'), {
		target: { files: [new File(['{"frames":[]}'], 'example.json')] }
	});
	const pool = panel.getByText('Run shared pool example');
	for (const name of ['Run synthetic example', 'Compare a temporary reservation', 'Run selected file']) {
		expect(panel.getByText(name)).toBeDisabled();
	}
	expect(pool).toBeDisabled();
	await fireEvent.click(pool);
	release();
	await flush();
	expect(pool).toBeDisabled();
	expect(api.getComparison).not.toHaveBeenCalled();
	await vi.advanceTimersByTimeAsync(1000);
	expect(api.getJob).toHaveBeenCalledWith('other');
	expect(api.goto).toHaveBeenCalledWith('/risk?scope=live&portfolio=replay&run=finished#portfolio', expect.anything());
	expect(pool).toBeDisabled();
	expect(api.startReplay).not.toHaveBeenCalled();
	expect(api.getPoolExample).not.toHaveBeenCalled();
	navigated();
	await flush();
});

it('retries failed discovery without submitting and follows exactly the requested pool job', async () => {
	api.listReplays.mockRejectedValueOnce(new Error('offline'));
	api.getPoolExample.mockResolvedValue({ frames: [] });
	api.startReplay.mockResolvedValue({ id: 'pool', status: 'queued' });
	api.getJob.mockResolvedValue({ id: 'pool', status: 'succeeded', result_id: 'pool-report' });
	const panel = render(ReplayPanel, { runId: '' });
	await flush();
	const pool = panel.getByText('Run shared pool example');
	expect(pool).toBeDisabled();
	await fireEvent.click(panel.getByText('Retry read'));
	await flush();
	expect(pool).toBeEnabled();
	expect(api.startReplay).not.toHaveBeenCalled();
	await fireEvent.click(pool);
	await flush();
	expect(pool).toBeDisabled();
	expect(api.startReplay).toHaveBeenCalledExactlyOnceWith({ frames: [] });
	await vi.advanceTimersByTimeAsync(1000);
	expect(api.getJob).toHaveBeenCalledExactlyOnceWith('pool');
	expect(api.goto).toHaveBeenCalledWith('/risk?scope=live&portfolio=replay&run=pool-report#portfolio', expect.anything());
});

it('leaves an explicitly selected comparison in place while a different job runs', async () => {
	api.listReplays.mockResolvedValue({ items: [], jobs: [active] });
	api.getComparison.mockResolvedValue(null);
	render(ReplayPanel, { runId: 'selected' });
	await vi.advanceTimersByTimeAsync(2000);
	expect(api.getComparison).toHaveBeenCalledExactlyOnceWith('selected');
	expect(api.getJob).not.toHaveBeenCalled();
	expect(api.goto).not.toHaveBeenCalled();
});

it('only retries the accepted job if polling fails, even when another simulation starts', async () => {
	api.startReplay.mockResolvedValue({ id: 'mine', status: 'queued' });
	api.getJob.mockRejectedValueOnce(new Error('offline'))
		.mockResolvedValueOnce({ id: 'mine', status: 'succeeded', result_id: 'report' });
	const panel = render(ReplayPanel, { runId: '' });
	await flush();
	const button = panel.getByText('Run synthetic example');
	await fireEvent.click(button);
	await vi.advanceTimersByTimeAsync(1000);
	expect(button).toBeDisabled();
	api.listReplays.mockResolvedValue({ items: [], jobs: [active] });
	await fireEvent.click(panel.getByText('Retry read'));
	await vi.advanceTimersByTimeAsync(1000);
	expect(api.listReplays).toHaveBeenCalledTimes(1);
	expect(api.startReplay).toHaveBeenCalledTimes(1);
	expect(api.getJob.mock.calls).toEqual([['mine'], ['mine']]);
	expect(api.goto).toHaveBeenCalledExactlyOnceWith('/risk?scope=live&portfolio=replay&run=report#portfolio', expect.anything());
});
