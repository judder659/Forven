import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { get, type Writable } from 'svelte/store';
import { page } from '$app/stores';
import { closePaperPosition, getForvenDashboard, getForvenRisk, getPaperSessions, type PaperTradingSession, type ForvenDashboardResponse } from '$lib/api';
import { load as legacyDesk } from '../routes/trading/+page';
import TradingDesk from '$lib/components/trading/desk/TradingDesk.svelte';

vi.mock('$app/stores', async () => {
	const { writable } = await import('svelte/store');
	return { page: writable() };
});
vi.mock('$app/navigation', () => ({
	goto: async (url: URL, { state }: { state: unknown }) => route.set({ url, state })
}));
vi.mock('$lib/api', () => ({
	getPaperSessions: vi.fn(),
	closePaperPosition: vi.fn(),
	getForvenDashboard: vi.fn(async () => ({ account: { network: 'testnet', account_scope: 'a'.repeat(64) } })),
	getForvenRisk: vi.fn(async () => ({})),
	getPaperSessionChart: async () => ({ bars: [], markers: [] })
}));
vi.mock('$lib/api/dashboard', () => ({ getSchedulerJobs: async () => [] }));
vi.mock('$lib/api/desk', () => ({
	getFleet: async () => null, getMarketContext: async () => null,
	getJournal: async () => ({ events: [] }), getDeskFills: async () => ({ fills: [] })
}));
vi.mock('$lib/api/probation', () => ({ getProbationOverview: async () => null }));
vi.mock('$lib/api/liveNetting', () => ({ getLiveNetting: async () => null }));
vi.mock('$lib/stores/forvenWebSocket', async () => {
	const { writable } = await import('svelte/store');
	return { forvenLivePrices: writable({}), forvenWsConnected: writable(false) };
});

const route = page as unknown as Writable<{ url: URL; state: unknown }>;
const sessions = vi.mocked(getPaperSessions);
const a = { id: 'session-a', account_scope: 'a'.repeat(64), strategy_id: 'S00001', strategy_name: 'Alpha', symbol: 'BTC/USDT',
	timeframe: '1h', status: 'watching', trade_mode: 'both', capital: 1000, current_price: 101 } as PaperTradingSession;
const b = { ...a, id: 'session-b', strategy_id: 'S00002', strategy_name: 'Beta' };
const selected = () => screen.queryAllByTestId('desk-rail-item').filter(el => el.getAttribute('aria-pressed') === 'true');

describe.each(['paper', 'live'] as const)('%s desk selection', mode => {
	const key = 'forven.' + mode + '.selectedSessionId';
	function navigate(query: string) {
		route.set({ url: new URL('http://localhost/' + mode + '-trades' + query), state: {} });
	}

	beforeEach(() => {
		window.localStorage.clear();
		window.localStorage.setItem(key, b.id);
		sessions.mockReset().mockResolvedValue([b]);
		navigate('?select=S00001&keep=1#chart');
	});
	afterEach(cleanup);

	it('leaves a missing or archived link unselected until the user picks a row', async () => {
		render(TradingDesk, { props: { mode } });
		const row = await screen.findByTestId('desk-rail-item');
		expect(selected()).toHaveLength(0);
		expect(screen.queryByTestId('desk-ticket-review')).toBeNull();
		const notice = screen.getByTestId('desk-target-unavailable');
		expect(notice).toHaveTextContent('S00001');
		expect(notice.querySelector('a')).toHaveAttribute('href', '/all-trades');
		expect(get(route).url.searchParams.get('select')).toBe('S00001');
		await fireEvent.click(row);
		expect(selected()).toEqual([row]);
		expect(get(route).url.search + get(route).url.hash).toBe('?select=session-b&keep=1&deskStrategy=S00002#chart');
	});

	it('pins a manual choice on ordinary entry across Back, reload and a reused session id', async () => {
		navigate('?keep=1#chart');
		sessions.mockResolvedValue([a, b]);
		const first = render(TradingDesk, { props: { mode } });
		await waitFor(() => expect(selected()[0]).toHaveTextContent(b.strategy_id!));
		const choose = (id: string) => fireEvent.click(screen.getAllByTestId('desk-rail-item')
			.find(row => row.textContent?.includes(id))!);
		await choose(a.strategy_id!);
		const pinned = get(route).url;
		expect(pinned.searchParams.get('select')).toBe(a.id);
		expect(pinned.searchParams.get('deskStrategy')).toBe(a.strategy_id);
		expect(pinned.searchParams.get('keep')).toBe('1');
		expect(pinned.hash).toBe('#chart');
		await choose(b.strategy_id!);
		expect(selected()[0]).toHaveTextContent(b.strategy_id!);
		navigate(pinned.search + pinned.hash);
		await waitFor(() => expect(selected()[0]).toHaveTextContent(a.strategy_id!));
		first.unmount();
		sessions.mockResolvedValue([b, { ...a, id: 'replacement' }, { ...b, id: a.id }]);
		render(TradingDesk, { props: { mode } });
		await screen.findByTestId('desk-target-unavailable');
		expect(selected()).toHaveLength(0);
		expect(screen.queryByTestId('desk-ticket-review')).toBeNull();
	});

	it('discards an unsubmitted review when history changes the selected session', async () => {
		const position = { position_review: 'c'.repeat(64), id: 'old', symbol: a.symbol, side: 'long' as const,
			entry_time: '2026-01-01T00:00:00Z', size: 1, entry_price: 100, current_price: 101,
			unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		sessions.mockResolvedValue([{ ...a, position }, b]);
		navigate('?select=session-a&deskStrategy=S00001');
		render(TradingDesk, { props: { mode } });
		const card = await screen.findByTestId('desk-position-card');
		await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
		expect(screen.getByTestId('desk-confirm')).toBeVisible();
		navigate('?select=session-b&deskStrategy=S00002');
		await waitFor(() => expect(screen.queryByTestId('desk-confirm')).toBeNull());
		expect(selected()[0]).toHaveTextContent(b.strategy_id!);
		expect(screen.getByRole('alert')).toHaveTextContent('Review it again');
	});

	it('tracks the requested identity through empty, late and removed sessions', async () => {
		sessions.mockResolvedValueOnce([]).mockResolvedValueOnce([b, a]);
		render(TradingDesk, { props: { mode } });
		await screen.findByTestId('desk-target-unavailable');
		await fireEvent(document, new Event('visibilitychange'));
		await waitFor(() => expect(selected()[0]).toHaveTextContent(a.strategy_id!));
		await fireEvent(document, new Event('visibilitychange'));
		await screen.findByTestId('desk-target-unavailable');
		expect(selected()).toHaveLength(0);
		expect(screen.queryByTestId('desk-ticket-review')).toBeNull();
	});

	it('honours session links and same-page navigation, rejecting ambiguous strategy links', async () => {
		sessions.mockResolvedValue([a, b, { ...a, id: 'another-a' }]);
		navigate('?select=session-a');
		render(TradingDesk, { props: { mode } });
		await waitFor(() => expect(selected()[0]).toHaveTextContent(a.strategy_id!));
		navigate('?select=S00001');
		await screen.findByTestId('desk-target-unavailable');
		expect(selected()).toHaveLength(0);
		navigate('?select=S00002');
		await waitFor(() => expect(selected()[0]).toHaveTextContent(b.strategy_id!));
	});

	it('cancels a pending confirmation if a refresh replaces its position', async () => {
		const position = { position_review: 'c'.repeat(64), id: 'old', symbol: a.symbol, side: 'long' as const, entry_time: '2026-01-01T00:00:00Z',
			size: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		sessions.mockResolvedValueOnce([{ ...a, position }])
			.mockResolvedValue([{ ...a, position: { ...position, id: 'new' } }]);
		render(TradingDesk, { props: { mode } });
		const card = await screen.findByTestId('desk-position-card');
		await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
		expect(screen.getByTestId('desk-confirm')).toHaveTextContent(a.strategy_id!);
		await fireEvent(document, new Event('visibilitychange'));
		await waitFor(() => expect(screen.queryByTestId('desk-confirm')).toBeNull());
		expect(screen.getByRole('alert')).toHaveTextContent('Review it again');
	});

	it('requires a position review even when the session and wallet are known', async () => {
		const position = { id: 'one', symbol: a.symbol, side: 'long' as const, entry_time: '2026-01-01T00:00:00Z',
			size: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		sessions.mockResolvedValue([{ ...a, position }]);
		render(TradingDesk, { props: { mode } });
		const card = await screen.findByTestId('desk-position-card');
		await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
		expect(screen.queryByTestId('desk-confirm')).toBeNull();
		expect(screen.getByRole('alert')).toHaveTextContent('Position details are incomplete');
	});

	it.each(['timer', 'submit'])('expires the review despite fresh background polls (%s)', async path => {
		vi.useFakeTimers();
		vi.mocked(closePaperPosition).mockClear();
		try {
			const position = { id: 'first', position_review: 'd'.repeat(64), symbol: a.symbol, side: 'long' as const,
				entry_time: '2026-01-01T00:00:00Z', size: 1, entry_price: 100, current_price: 101,
				unrealized_pnl: 1, unrealized_pnl_pct: 1 };
			sessions.mockResolvedValue([{ ...a, position }]);
			render(TradingDesk, { props: { mode } });
			await vi.advanceTimersByTimeAsync(1_000);
			const close = within(screen.getByTestId('desk-position-card')).getByRole('button', { name: 'Close' });
			await fireEvent.click(close);
			await vi.advanceTimersByTimeAsync(44_000);
			expect(sessions.mock.calls.length).toBeGreaterThan(1);
			const submit = screen.getByTestId('desk-confirm-go');
			if (path === 'timer') {
				await vi.advanceTimersByTimeAsync(1_000);
			} else {
				// A background tab may resume before its next timer tick.
				vi.setSystemTime(Date.now() + 1_000);
				await fireEvent.click(submit);
			}
			expect(closePaperPosition).not.toHaveBeenCalled();
			expect(screen.queryByTestId('desk-confirm')).toBeNull();
			expect(screen.getByRole('alert')).toHaveTextContent(/review expired/i);
			await fireEvent.click(close);
			expect(screen.getByTestId('desk-confirm')).toBeVisible();
		} finally {
			vi.useRealTimers();
		}
	});

	it('sends one reviewed close and requires a new decision after the API reports a conflict', async () => {
		const { closePaperPosition: sendClose } = await import('$lib/api/paper');
		const position = { id: 'first', position_review: 'd'.repeat(64), symbol: a.symbol, side: 'long' as const,
			entry_time: '2026-01-01T00:00:00Z', size: 1, entry_price: 100, current_price: 101,
			unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		const replacement = { ...position, id: 'next', size: 2, position_review: 'e'.repeat(64) };
		sessions.mockResolvedValueOnce([{ ...a, position }]).mockResolvedValue([{ ...a, position: replacement }]);
		const request = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({
			detail: 'The position changed. Refresh and review the action again.'
		}), { status: 409 }));
		vi.stubGlobal('fetch', request);
		vi.mocked(closePaperPosition).mockImplementationOnce(sendClose);
		try {
			render(TradingDesk, { props: { mode } });
			const card = await screen.findByTestId('desk-position-card');
			await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
			const submit = screen.getByTestId('desk-confirm-go');
			await Promise.all([fireEvent.click(submit), fireEvent.click(submit)]);
			await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('The position changed'));
			await waitFor(() => expect(sessions).toHaveBeenCalledTimes(2));
			expect(screen.queryByTestId('desk-confirm')).toBeNull();
			expect(request).toHaveBeenCalledTimes(1);
			const [url, init] = request.mock.calls[0];
			expect(url).toBe('/api/paper/sessions/session-a/close-position');
			expect(init.method).toBe('POST');
			expect(init.headers.get('X-Forven-Account-Scope')).toBe(mode === 'live' ? 'a'.repeat(64) : 'paper');
			expect(init.headers.get('X-Forven-Position-Review')).toBe(position.position_review);
		} finally {
			vi.unstubAllGlobals();
		}
	});

	it('ignores a slow response that would resurrect an unavailable target', async () => {
		let finish!: (rows: PaperTradingSession[]) => void;
		const slow = new Promise<PaperTradingSession[]>((resolve) => { finish = resolve; });
		sessions.mockReturnValueOnce(slow);
		render(TradingDesk, { props: { mode } });
		await fireEvent(document, new Event('visibilitychange'));
		await screen.findByTestId('desk-target-unavailable');
		finish([a]);
		await slow;
		await Promise.resolve();
		expect(selected()).toHaveLength(0);
		expect(screen.getByTestId('desk-rail-item')).toHaveTextContent(b.strategy_id!);
	});

	it.each(['?select=', '?select=S00001&select=S00002', '?deskStrategy=S00002',
		'?select=session-b&deskStrategy=S00002&deskStrategy=S00002', '?select=S00002&deskStrategy=S00002'])('rejects malformed target %s', async query => {
		navigate(query);
		render(TradingDesk, { props: { mode } });
		await screen.findByTestId('desk-target-unavailable');
		expect(selected()).toHaveLength(0);
	});

	it('falls back on ordinary entry if the saved session is gone', async () => {
		navigate('');
		sessions.mockResolvedValue([a]);
		render(TradingDesk, { props: { mode } });
		await waitFor(() => expect(selected()[0]).toHaveTextContent(a.strategy_id!));
	});

	it('retains ordinary entry with a saved session', async () => {
		navigate('');
		sessions.mockResolvedValue([a, b]);
		render(TradingDesk, { props: { mode } });
		await waitFor(() => expect(selected()[0]).toHaveTextContent(b.strategy_id!));
	});
});

it.each([
	['?view=live&select=S1&select=S2', '/live-trades?select=S1&select=S2'],
	['?select=', '/paper-trades?select='],
	['?select=compat%3Astrategy%3AS1', '/paper-trades?select=compat%3Astrategy%3AS1'],
	['?view=live&select=session-a&deskStrategy=S00001', '/live-trades?select=session-a&deskStrategy=S00001'],
	['?view=live', '/live-trades']
])('preserves the selection contract on legacy links %s', (query, location) => {
	const url = new URL('http://localhost/trading' + query);
	expect(() => legacyDesk({ url } as Parameters<typeof legacyDesk>[0])).toThrow(expect.objectContaining({ status: 307, location }));
});

describe('exchange status refresh', () => {
	const status = vi.mocked(getForvenDashboard);
	beforeEach(() => {
		route.set({ url: new URL('http://localhost/live-trades?select=S00001'), state: {} });
		sessions.mockReset().mockResolvedValue([a]);
		status.mockReset().mockResolvedValue({ account: { network: 'testnet', account_scope: 'a'.repeat(64) } });
		vi.mocked(getForvenRisk).mockReset().mockResolvedValue({});
	});
	afterEach(() => { cleanup(); vi.useRealTimers(); });

	it('keeps the desk safe on an outage, recovers in place and ignores an older response', async () => {
		let resolve!: (dashboard: ForvenDashboardResponse) => void;
		const pending = new Promise<ForvenDashboardResponse>(done => { resolve = done; });
		status.mockRejectedValueOnce(new Error('offline')).mockReturnValueOnce(pending);
		render(TradingDesk, { props: { mode: 'live' } });
		const line = screen.getByTestId('desk-status');
		await screen.findByTestId('desk-ticket-review');
		expect(line).toHaveTextContent('network unknown');
		expect(line).toHaveTextContent('7 checks unknown');
		expect(screen.getByTestId('desk-ticket-review')).toBeDisabled();
		await fireEvent(window, new Event('forven:reconnected'));
		await fireEvent(window, new Event('forven:reconnected'));
		await waitFor(() => expect(line).toHaveTextContent('testnet'));
		resolve({ account: { network: 'mainnet', account_scope: 'a'.repeat(64) }, trading_allowed: true });
		await pending;
		await Promise.resolve();
		expect(line).toHaveTextContent('testnet');
		expect(line).not.toHaveTextContent('Account checks passed');
		expect(screen.getByTestId('desk-ticket-review')).toBeDisabled();
	});

	it.each(['dashboard', 'session', 'both', 'unchanged'])('binds the review to the wallet when %s refreshes', async change => {
		vi.mocked(closePaperPosition).mockClear();
		const position = { position_review: 'c'.repeat(64), id: 'one', symbol: a.symbol, side: 'long' as const, entry_time: '2026-01-01T00:00:00Z',
			size: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		sessions.mockResolvedValue([{ ...a, position }]);
		render(TradingDesk, { props: { mode: 'live' } });
		const card = await screen.findByTestId('desk-position-card');
		await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
		expect(screen.getByTestId('desk-confirm')).toBeVisible();
		if (change === 'unchanged') {
			await fireEvent.click(screen.getByTestId('desk-confirm-go'));
			expect(closePaperPosition).toHaveBeenCalledWith(a.id, undefined, 'a'.repeat(64), position.position_review);
			return;
		}
		if (change !== 'session') status.mockResolvedValue({ account: { network: 'testnet', account_scope: 'b'.repeat(64) } });
		if (change !== 'dashboard') sessions.mockResolvedValue([{ ...a, position, account_scope: 'b'.repeat(64) }]);
		await fireEvent(window, new Event('forven:reconnected'));
		await waitFor(() => expect(screen.queryByTestId('desk-confirm')).toBeNull());
		expect(closePaperPosition).not.toHaveBeenCalled();
	});

	it('invalidates the confirmation on a network change even if the position is unchanged', async () => {
		const position = { position_review: 'c'.repeat(64), id: 'one', symbol: a.symbol, side: 'long' as const, entry_time: '2026-01-01T00:00:00Z',
			size: 1, entry_price: 100, current_price: 101, unrealized_pnl: 1, unrealized_pnl_pct: 1 };
		sessions.mockResolvedValue([{ ...a, position }]);
		render(TradingDesk, { props: { mode: 'live' } });
		const card = await screen.findByTestId('desk-position-card');
		await fireEvent.click(within(card).getByRole('button', { name: 'Close' }));
		expect(screen.getByTestId('desk-confirm')).toHaveTextContent('Testnet · simulated orders');
		status.mockResolvedValue({ account: { network: 'mainnet', account_scope: 'a'.repeat(64) } });
		await fireEvent(window, new Event('forven:reconnected'));
		await waitFor(() => expect(screen.queryByTestId('desk-confirm')).toBeNull());
		expect(screen.getByTestId('desk-status')).toHaveTextContent('mainnet');
	});

	it('rejects a stale network despite an old recovery label and clears the warning on retry', async () => {
		status.mockResolvedValueOnce({ account: { degraded: true, network: null }, recovery: { network: 'testnet' } });
		render(TradingDesk, { props: { mode: 'live' } });
		await screen.findByText(/Wallet data is incomplete/);
		expect(screen.getByTestId('desk-status')).toHaveTextContent('network unknown');
		expect(screen.getByTestId('desk-ticket-review')).toBeDisabled();
		await fireEvent(window, new Event('forven:reconnected'));
		await waitFor(() => expect(screen.queryByText(/Wallet data is incomplete/)).toBeNull());
		expect(screen.getByTestId('desk-status')).toHaveTextContent('testnet');
	});

	it('expires unrefreshed data even while the next request is outstanding', async () => {
		vi.useFakeTimers();
		render(TradingDesk, { props: { mode: 'live' } });
		await vi.advanceTimersByTimeAsync(1_000);
		expect(screen.getByTestId('desk-status')).toHaveTextContent('testnet');
		status.mockReturnValue(new Promise(() => {}));
		await vi.advanceTimersByTimeAsync(45_000);
		expect(screen.getByTestId('desk-status')).toHaveTextContent('network unknown');
		expect(screen.getByTestId('desk-ticket-review')).toBeDisabled();
	});
});
