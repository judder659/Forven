import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AllTrades from '../routes/all-trades/+page.svelte';
import Backtests from '../routes/lab/backtests/+page.svelte';

const api = vi.hoisted(() => ({
	getForvenAllTrades: vi.fn(), getForvenTradesStats: vi.fn(), getResultsPage: vi.fn(),
}));
vi.mock('$lib/api', () => api);
vi.mock('$lib/stores/forvenWebSocket', async () => ({
	forvenLivePrices: (await import('svelte/store')).readable({}),
}));

const trades = { trades: [], total: 0, offset: 0, limit: 100, status: null };
const history = { items: [], total: 0, offset: 0, symbols: [], types: [] };

beforeEach(() => {
	api.getForvenAllTrades.mockResolvedValue(trades);
	api.getForvenTradesStats.mockResolvedValue(null);
	api.getResultsPage.mockResolvedValue(history);
});

afterEach(() => {
	cleanup();
	sessionStorage.clear();
	vi.resetAllMocks();
});

describe('History without rows', () => {
	it('retries a failed initial trade read without treating the failure as an empty ledger', async () => {
		render(AllTrades, { data: { initialPage: null, initialStats: null } });
		expect(screen.getByRole('alert')).toHaveTextContent('Trade history unavailable');
		expect(screen.queryByRole('link', { name: 'Open Paper Trades' })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
		expect(await screen.findByRole('link', { name: 'Open Paper Trades' })).toHaveAttribute('href', '/paper-trades');
		expect(screen.queryByRole('table')).toBeNull();
	});

	it('clears a trade filter and restores the real table', async () => {
		render(AllTrades, { data: { initialPage: trades, initialStats: null } });
		await fireEvent.click(screen.getByRole('button', { name: 'CLOSED' }));
		const clear = await screen.findByRole('button', { name: 'Clear filters' });
		expect(screen.queryByRole('table')).toBeNull();
		api.getForvenAllTrades.mockResolvedValueOnce({ ...trades, total: 1, trades: [{ id: 'T1', asset: 'BTC' }] });
		await fireEvent.click(clear);
		expect(await screen.findByRole('table')).toHaveTextContent('BTC');
		expect(api.getForvenAllTrades.mock.calls.at(-1)?.[0]).not.toHaveProperty('status');
	});

	it('offers another read before inviting a user to run their first example', async () => {
		api.getResultsPage.mockRejectedValueOnce(new Error('History offline'));
		render(Backtests);
		expect(await screen.findByRole('alert')).toHaveTextContent('History offline');
		expect(screen.queryByRole('link', { name: 'Try an example' })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
		expect(await screen.findByRole('link', { name: 'Try an example' })).toHaveAttribute('href', '/backtest/new?example=1');
		expect(screen.queryByRole('table')).toBeNull();
	});

	it('restores saved backtests after clearing a search with zero matches', async () => {
		render(Backtests);
		const search = screen.getByLabelText('Search backtests');
		await fireEvent.input(search, { target: { value: 'unmatched' } });
		await screen.findByText('No backtests match these filters.');
		expect(screen.queryByRole('table')).toBeNull();
		api.getResultsPage.mockResolvedValueOnce({ ...history, total: 1, items: [{ id: 'BT-1', strategy_id: 'S00001' }] });
		await fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }));
		await waitFor(() => expect(screen.getByRole('table')).toHaveTextContent('BT-1'));
		expect(search).toHaveValue('');
	});
});
