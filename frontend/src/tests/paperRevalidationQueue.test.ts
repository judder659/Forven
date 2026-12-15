import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import type { PaperRevalidationOverview, PaperRevalidation } from '$lib/api/paper';

const get = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/paper', () => ({ getPaperRevalidation: get }));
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
	afterEach(() => { cleanup(); get.mockReset(); });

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
