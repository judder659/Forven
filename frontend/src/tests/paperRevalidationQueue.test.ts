import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import type { PaperRevalidationOverview, PaperRevalidation } from '$lib/api/paper';

const get = vi.hoisted(() => vi.fn());
const retry = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/paper', () => ({ getPaperRevalidation: get, retryPaperRevalidation: retry }));
import PaperRevalidationQueue from '$lib/components/lifecycle/PaperRevalidationQueue.svelte';

function data(status: PaperRevalidation['status'] = 'running', id = 'S/01'): PaperRevalidationOverview {
	return {
		engine_version: 13, counts: { queued: 638, running: 1, retry: 1, held: 13, passed: 25 },
		total: 678, filtered_total: status === 'held' ? 13 : 678, items: [{
			strategy_id: id, status, message: 'Missing hourly candles', action: 'Open Data to check coverage.',
			updated_at: '2026-12-12', next_attempt_at: null, reason_code: 'data', attempts: 1, result_id: null,
		}],
	};
}

describe('paper revalidation queue', () => {
	afterEach(() => { cleanup(); get.mockReset(); retry.mockReset(); });

	it('keeps the queue link target while loading and shows Manual mode guidance', async () => {
		const waiting = data('retry');
		Object.assign(waiting.items[0], {
			action: 'Manual mode pauses automatic paper rechecks. Review System mode in Settings → Automation.',
			automatic_paused: true, next_attempt_at: '2026-12-30T02:00:00Z',
		});
		let finish!: (value: PaperRevalidationOverview) => void;
		get.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
		const view = render(PaperRevalidationQueue);
		expect(view.container.querySelector('#paper-rechecks')).toBeInTheDocument();
		finish(waiting);
		await fireEvent.click(await screen.findByRole('button', { name: /View all/ }));
		expect(await screen.findByText(/Manual mode pauses automatic paper rechecks/)).toBeVisible();
		expect(screen.queryByText(/Next attempt/)).toBeNull();
	});

	it('keeps a damaged research policy on hold until a reviewed cutoff is available', async () => {
		const broken = data('held');
		Object.assign(broken.items[0], {
			reason_code: 'holdout_configuration', message: 'The research cutoff could not be verified.',
			action: 'Restore the saved research holdout.', retry_token: null,
		});
		const repaired = structuredClone(broken);
		repaired.items[0].action = 'Review the restored cutoff of 2026-01-01 UTC before rechecking in paper.';
		repaired.items[0].retry_token = 'repaired-policy';
		get.mockResolvedValueOnce(data()).mockResolvedValueOnce(broken).mockResolvedValueOnce(repaired);
		render(PaperRevalidationQueue);
		await fireEvent.click(await screen.findByRole('button', { name: /Needs review/ }));
		expect(await screen.findByText('Restore the saved research holdout.')).toBeTruthy();
		expect(screen.queryByRole('button', { name: /Recheck saved settings/ })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Refresh rechecks' }));
		expect(await screen.findByText(/2026-01-01 UTC/)).toBeTruthy();
		expect(screen.getByRole('button', { name: /Recheck saved settings/ })).toBeTruthy();
		expect(retry).not.toHaveBeenCalled();
	});

	it('offers a single targeted recheck only with a current held token and refreshes that page', async () => {
		const held = data('held');
		held.items[0].retry_token = 'current-review';
		held.items.push(data('held', 'other').items[0], { ...data('passed', 'passed').items[0], retry_token: 'ignored' });
		get.mockResolvedValueOnce(data()).mockResolvedValueOnce(held).mockResolvedValueOnce(data('held', 'other'));
		let resolve!: (value: unknown) => void;
		retry.mockReturnValueOnce(new Promise(done => { resolve = done; }));
		render(PaperRevalidationQueue);
		await fireEvent.click(await screen.findByRole('button', { name: /Needs review/ }));
		const button = await screen.findByRole('button', { name: /Recheck saved settings for S\/01/ });
		expect(screen.getAllByRole('button', { name: /Recheck saved settings/ })).toHaveLength(1);
		await fireEvent.click(button);
		expect((button as HTMLButtonElement).disabled).toBe(true);
		expect(retry).toHaveBeenCalledWith('S/01', 'current-review');
		expect((screen.getByRole('button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(true);
		resolve({ ok: true, status: 'queued' });
		expect(await screen.findByText(/Queued another paper check for S\/01/)).toBeTruthy();
		await waitFor(() => expect(get).toHaveBeenCalledTimes(3));
		expect(get).toHaveBeenLastCalledWith(10, 0, 'held');
		expect(retry).toHaveBeenCalledTimes(1);
		expect(screen.queryByRole('button', { name: /Recheck saved settings/ })).toBeNull();
	});

	it('refreshes a changed or uncertain result without retrying the operation', async () => {
		const held = data('held');
		held.items[0].retry_token = 'old';
		get.mockResolvedValueOnce(held).mockResolvedValueOnce(data('retry'));
		retry.mockRejectedValueOnce(new Error('The paper stay changed.'));
		render(PaperRevalidationQueue);
		await fireEvent.click(await screen.findByRole('button', { name: /View all/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recheck saved settings/ }));
		expect((await screen.findByRole('alert')).textContent).toContain('The paper stay changed.');
		expect(get).toHaveBeenCalledTimes(2);
		expect(retry).toHaveBeenCalledTimes(1);
		expect(screen.queryByRole('button', { name: /Recheck saved settings/ })).toBeNull();
	});

	it('keeps aggregate counts when filtering and paginates only on request', async () => {
		get.mockResolvedValueOnce(data()).mockResolvedValueOnce(data('held')).mockResolvedValueOnce(data('held', 'S/11'));
		render(PaperRevalidationQueue);
		expect(await screen.findByText('Engine 13')).toBeTruthy();
		expect(get).toHaveBeenCalledWith(10, 0, undefined);
		expect(screen.getByText('638')).toBeTruthy();
		expect(screen.getByText('25')).toBeTruthy();
		expect(screen.queryByText('Missing hourly candles')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: /Needs review/ }));
		expect(await screen.findByText('Missing hourly candles')).toBeTruthy();
		expect(screen.getByText('Open Data to check coverage.')).toBeTruthy();
		expect(screen.getByRole('link', { name: 'S/01' }).getAttribute('href')).toBe('/lab/strategy/S%2F01');
		expect(get).toHaveBeenLastCalledWith(10, 0, 'held');
		expect(screen.getByText(/of 13/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Next' }));
		await waitFor(() => expect(get).toHaveBeenLastCalledWith(10, 10, 'held'));
		expect(await screen.findByRole('link', { name: 'S/11' })).toBeTruthy();
		expect((screen.getByRole('button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(true);
	});

	it('gives a retry on errors, retracts the unavailable state when a clean profile has no work', async () => {
		get.mockRejectedValueOnce(new Error('Service busy')).mockResolvedValueOnce({ ...data(), total: 0, filtered_total: 0, items: [] });
		const view = render(PaperRevalidationQueue);
		await fireEvent.click(await screen.findByRole('button', { name: 'Retry rechecks' }));
		await waitFor(() => expect(view.container.textContent?.trim()).toBe(''));
		expect(get).toHaveBeenCalledTimes(2);
	});
});
