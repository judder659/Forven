import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';

const get = vi.hoisted(() => vi.fn());
const approve = vi.hoisted(() => vi.fn());
const retry = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/engineReview', () => ({ getEngineReview: get, approveEngineReview: approve, retryEngineReplay: retry }));
import LiveEngineReview from '$lib/components/lifecycle/LiveEngineReview.svelte';

const matched = {
	strategy_id: 'S1', result_id: 'report1', attempt: 'one', status: 'matched', previous_version: 15,
	previous_result_id: 'report0', previous_created_at: '2025-02-01T12:34:56Z', created_at: '2025-03-01T14:00:00Z',
	include_funding: true, funding_complete: true, leverage: 1, fee_bps: 3, slippage_bps: 1,
	symbol: 'ADA', timeframe: '4h', trades: 12, warnings: ['Review funding policy'], total_return_pct: 0.2,
	max_drawdown_pct: 0.05, start_date: '2024-01-01', end_date: '2025-01-01'
};
const held = { strategy_id: 'S2', status: 'held', reason: 'Trades changed', attempt: 'two', previous_version: 15 };
const report = { engine_version: 16, network: 'mainnet', review_id: 'review', items: [matched, held] };

afterEach(() => { cleanup(); vi.useRealTimers(); vi.resetAllMocks(); });

it('keeps the fragment target while loading and after the group clears', async () => {
	let done!: (value: unknown) => void;
	get.mockImplementation(() => new Promise(resolve => { done = resolve; }));
	render(LiveEngineReview);
	const target = document.getElementById('live-engine-review');
	expect(target?.textContent).toContain('Checking live engine replays');
	done({ ...report, items: [], review_id: null });
	await screen.findByText(/No shared-pool engine replays/);
	expect(document.getElementById('live-engine-review')).toBe(target);
	expect(screen.queryByRole('textbox')).toBeNull();
});

it('explains paused updates and links both dated reports before approval', async () => {
	get.mockResolvedValue(report);
	render(LiveEngineReview);
	await fireEvent.click(await screen.findByText('Review live replays'));
	expect(screen.getByText(/Updates are paused/)).toBeTruthy();
	expect(screen.getByRole('link', { name: 'Previous report' }).getAttribute('href')).toBe('/lab/strategy/S1?resultId=report0');
	expect(screen.getByRole('link', { name: 'Replay report' }).getAttribute('href')).toBe('/lab/strategy/S1?resultId=report1');
	expect(screen.getByText(/report0 · 2025-02-01 12:34 UTC/)).toBeTruthy();
	expect(screen.getByText(/report1 · 2025-03-01 14:00 UTC/)).toBeTruthy();
	expect(approve).not.toHaveBeenCalled();
});

it.each([401, 403])('clears actionable results on a %s refresh and identifies lost access', async status => {
	vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
	get.mockResolvedValueOnce(report).mockRejectedValueOnce(new ApiError(status, 'Forbidden'));
	render(LiveEngineReview);
	await screen.findByText('Review live replays');
	await vi.advanceTimersByTimeAsync(30_000);
	expect(screen.getByRole('alert').textContent).toContain('Operator access');
	expect(screen.queryByText('Review live replays')).toBeNull();
	expect(approve).not.toHaveBeenCalled();
});

it('requires explicit confirmation of the exact matched group and clears the review after approval', async () => {
	get.mockResolvedValueOnce(report).mockResolvedValue({ ...report, items: [held], review_id: null });
	approve.mockResolvedValue({ approved: 1 });
	render(LiveEngineReview);
	await fireEvent.click(await screen.findByText('Review live replays'));
	expect(screen.getByText('Trades changed')).toBeTruthy();
	expect(screen.getByText('Review funding policy')).toBeTruthy();
	expect(screen.getByText(/Real orders can resume/).textContent).toContain('mainnet');
	const submit = screen.getByRole('button', { name: /Approve 1 matched/ }) as HTMLButtonElement;
	expect(submit.disabled).toBe(true);
	expect(approve).not.toHaveBeenCalled();
	await fireEvent.input(screen.getByLabelText(/Type RENEW LIVE/), { target: { value: 'RENEW LIVE' } });
	submit.click();
	submit.click();
	expect(approve).toHaveBeenCalledExactlyOnceWith('review', 'RENEW LIVE');
	expect(await screen.findByText(/Renewed 1 live/)).toBeTruthy();
	expect(screen.queryByRole('textbox')).toBeNull();
});

it('never offers approval when the account is held and binds replay to one attempt', async () => {
	get.mockResolvedValue({ ...report, hold: 'Check the account', review_id: null, items: [held] });
	retry.mockResolvedValue({ queued: true });
	render(LiveEngineReview);
	await fireEvent.click(await screen.findByText('Review live replays'));
	expect(screen.queryByRole('textbox')).toBeNull();
	await fireEvent.click(screen.getByText('Replay again'));
	await waitFor(() => expect(retry).toHaveBeenCalledExactlyOnceWith('S2', 'two'));
	expect(approve).not.toHaveBeenCalled();
});

it('does not retry a failed confirmation against a new group', async () => {
	get.mockResolvedValueOnce(report).mockResolvedValue({ ...report, review_id: 'changed' });
	approve.mockRejectedValue(new Error('Refresh the review.'));
	render(LiveEngineReview);
	await fireEvent.click(await screen.findByText('Review live replays'));
	await fireEvent.input(screen.getByRole('textbox'), { target: { value: 'RENEW LIVE' } });
	await fireEvent.click(screen.getByText(/Approve 1 matched/));
	await screen.findByText('Refresh the review.');
	await fireEvent.click(screen.getByText('Review live replays'));
	expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('');
	expect(approve).toHaveBeenCalledTimes(1);
});
