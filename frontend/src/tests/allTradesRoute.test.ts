import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ForvenTrade, ForvenTradesPage } from '$lib/api';
import AllTrades from '../routes/all-trades/+page.svelte';

const api = vi.hoisted(() => ({
	getForvenAllTrades: vi.fn(), getForvenTradesStats: vi.fn(), markForvenTradeFailed: vi.fn(),
}));
vi.mock('$lib/api', () => api);
vi.mock('$lib/stores/forvenWebSocket', async () => ({
	forvenLivePrices: (await import('svelte/store')).readable({}),
}));

const trade: ForvenTrade = { id: 'trade-1', status: 'CLOSED', asset: 'BTC', signal_data: 'null' };
const reply = (row = trade, total = 1): ForvenTradesPage => ({
	trades: [row], total, limit: 100, offset: 0, status: null, sort: 'opened_at', sort_dir: 'desc',
});
const storageKey = 'forven.trades.view';

beforeEach(() => {
	vi.resetAllMocks();
	api.getForvenAllTrades.mockResolvedValue(reply());
	api.getForvenTradesStats.mockResolvedValue(null);
});
afterEach(() => {
	cleanup();
	sessionStorage.clear();
	vi.restoreAllMocks();
});

it('recovers from old partial storage and ignores invalid page, sort and filter values', async () => {
	sessionStorage.setItem(storageKey, JSON.stringify({
		statusFilter: 'CLOSED', assetFilter: 'btc', directionFilter: ['long'], executionFilter: 'live',
		fromDate: '2026-02-30', toDate: '2026-03-01', pageSize: 5000, offset: -4, sort: 'constructor', sortDir: 'invalid',
	}));
	render(AllTrades, { data: { initialPage: null, initialStats: null } });
	await screen.findByRole('button', { name: 'Toggle trade trade-1 detail' });
	expect(api.getForvenAllTrades).toHaveBeenCalledExactlyOnceWith({
		limit: 100, offset: 0, sort: 'opened_at', sort_dir: 'desc', status: 'CLOSED', asset: 'BTC', opened_to: '2026-03-01',
	});
	expect(api.getForvenTradesStats).toHaveBeenCalledExactlyOnceWith({ status: 'CLOSED', asset: 'BTC', opened_to: '2026-03-01' });
	expect(screen.queryByText('Trade history unavailable.')).toBeNull();
});

it('refreshes the restored page and expands a legacy trade with null JSON metadata', async () => {
	sessionStorage.setItem(storageKey, JSON.stringify({ offset: 100, pageSize: 50 }));
	api.getForvenAllTrades.mockResolvedValue(reply(trade, 200));
	render(AllTrades, { data: { initialPage: null, initialStats: null } });
	await fireEvent.click(await screen.findByRole('button', { name: 'Toggle trade trade-1 detail' }));
	expect(screen.getByText('Trade ID')).toBeVisible();
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	await waitFor(() => expect(api.getForvenAllTrades).toHaveBeenCalledTimes(2));
	expect(api.getForvenAllTrades).toHaveBeenLastCalledWith({ limit: 50, offset: 100, sort: 'opened_at', sort_dir: 'desc' });
});

it('checks the ledger before claiming an acknowledged failure changed the trade', async () => {
	const open = { ...trade, status: 'OPEN' };
	vi.spyOn(window, 'confirm').mockReturnValue(true);
	api.markForvenTradeFailed.mockResolvedValue({ ok: true, trade_id: trade.id, status: 'FAILED' });
	api.getForvenAllTrades.mockResolvedValue(reply(open));
	render(AllTrades, { data: { initialPage: reply(open), initialStats: null } });
	await fireEvent.click(screen.getByRole('button', { name: 'Mark Failed' }));
	expect(await screen.findByRole('alert')).toHaveTextContent('Could not confirm the FAILED status');
	expect(api.getForvenAllTrades).toHaveBeenCalledWith({ search: trade.id, limit: 100 });
	expect(screen.queryByText(/position released/)).toBeNull();
	expect(await screen.findByRole('button', { name: 'Mark Failed' })).toBeEnabled();
});
