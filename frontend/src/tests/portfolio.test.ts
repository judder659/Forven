import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import { getPortfolio, getReceipt, type PortfolioSnapshot, type Receipt } from '$lib/api/portfolio';
import { createPortfolioStore, type PortfolioState } from '$lib/stores/portfolio';
import DeskJournalList from '$lib/components/trading/desk/DeskJournalList.svelte';
import PortfolioBudgetStrip from '$lib/components/portfolio/PortfolioBudgetStrip.svelte';
import AllocationReceipt from '$lib/components/portfolio/AllocationReceipt.svelte';
import ExposureBreakdown from '$lib/components/portfolio/ExposureBreakdown.svelte';
import { price, receiptLink, scanLabel, usd, utcStamp, width } from '$lib/components/portfolio/display';

vi.mock('$lib/api/portfolio', async (original) => ({
	...(await original<typeof import('$lib/api/portfolio')>()),
	getPortfolio: vi.fn(), getReceipt: vi.fn(),
}));

function snapshot(): PortfolioSnapshot {
	return {
		schema_version: 1, revision: 'rev', snapshot_id: 's1', scope_id: 'scope1',
		scope: { network: 'testnet', profile: 'local', book: 'all', wallet: 'wallet-a' },
		policy_revision: null, engine: 'v1', as_of_ms: Date.now(), owner: 'strict', mode: 'observe',
		available: true, reasons: [], entry_permission: 'unverified', exit_health: 'monitored',
		equity_usd: '1000', mark_ms: 123, synced_ms: 456, sweep_ms: 456, watcher_ms: 456, equity_ms: 345,
		budget: {
			open_usd: '8', reserved_usd: '0.8', forward_usd: '7.5', probation_usd: '0.9',
			limit_usd: '50', remaining_usd: '41.2', margin_usd: '55', gross_usd: '200', utilization: '0.176'
		},
		floors: { daily_room_usd: '5', drawdown_room_usd: '15' },
		latest: {
			batch_id: 'b1', as_of_ms: 1, snapshot_id: 's1', complete: true,
			received: 7, expected: 7, counts: {skipped: 4}, reasons: []
		},
		last_complete: null, legs: [], groups: [], assets: []
	};
}

beforeEach(() => {
	vi.useFakeTimers();
	vi.mocked(getPortfolio).mockReset();
	vi.mocked(getReceipt).mockReset();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});
const flush = async () => vi.advanceTimersByTimeAsync(0);

describe('portfolio evidence', () => {
	it('keeps exact fixture amounts, true zero, and unavailable values distinct', () => {
		for (const value of [null, undefined, '', '  ', 'unavailable', NaN, Infinity]) expect(usd(value)).toBe('Unknown');
		expect(usd('0')).toBe('$0.00');
		expect(usd('.9')).toBe('$0.90');
		expect(usd('1.1648')).toBe('$1.1648');
		expect(usd('0.0002')).toBe('$0.0002');
		expect(usd('0.000000001')).toBe('$0.000000001');
		expect(width('100', '50')).toBe('100%');
		expect(width('0.48', '0.8')).toBe('60%');
		expect(width('0.48', null)).toBe('0%');
		const url = new URL(receiptLink('id+1', { asset: 'X&Y', run_id: 'A/B', mode: 'paper' }), 'https://example.test');
		expect(url.searchParams.get('decision')).toBe('id+1');
		expect(url.searchParams.get('asset')).toBe('X&Y');
		expect(url.searchParams.get('run_id')).toBe('A/B');
		expect(url.hash).toBe('#allocation-receipt');
	});

	it('separates the original order from an unconfirmed partial fill and preserves quote precision', async () => {
		expect(price('0.05081')).toBe('$0.05081');
		expect(utcStamp(5432)).toBe('1970-01-01 00:00:05.432 UTC');
		expect(utcStamp(null)).toBe('Unknown');
		const data = snapshot();
		data.available = false;
		data.orders = [{
			trade_id: 'T10', strategy_id: 'S10', source: 'manual', side: 'short', book: 'main', asset: 'DOGE',
			decision_id: null, state: 'acknowledged', claimed_ms: 5000, confirmed_ms: 5021,
			submitted_ms: 5400, ack_ms: 5432, refused_ms: null, units: '100', worst_price: '0.05002',
			stop: '0.052', reserved_usd: '0.198', price_limit: '0.05012', submitted_units: '100',
			reported_price: '0.05081', reported_units: '40'
		}];
		const view = render(ExposureBreakdown, { data });
		expect(view.getByText(/1 unresolved/)).toBeTruthy();
		expect(view.getByText('40 units at $0.05081')).toBeTruthy();
		expect(view.getByText('100 units · Limit $0.05012')).toBeTruthy();
		expect(view.getByText('1970-01-01 00:00:05.432 UTC')).toBeTruthy();
		expect(view.getByText(/remains reserved/)).toBeTruthy();
		expect(view.queryByText(/Decision receipt/)).toBeNull();
		await view.rerender({ data: { ...data, orders: [] } });
		expect(view.queryByText(/remains reserved/)).toBeNull();
	});

	it('distinguishes a silent scan, no scan, an incomplete scan and an all-skipped batch', () => {
		const batch = snapshot().latest!;
		expect(scanLabel(null)).toMatch(/No observed/);
		expect(scanLabel(batch)).toBe('All 4 skipped');
		expect(scanLabel({...batch, counts: {}})).toBe('No entry signals');
		expect(scanLabel({...batch, complete: false, received: 6})).toContain('Incomplete scan · 6/7');
		expect(scanLabel({...batch, counts: {filled: 1, skipped: 2}})).toContain('3 signals · 1 filled');
	});

	it('withholds portfolio capacity while the order tables are missing', async () => {
		vi.mocked(getPortfolio).mockRejectedValueOnce(new ApiError(503, 'portfolio_schema_incomplete'));
		const panel = render(PortfolioBudgetStrip, {network: 'testnet'});
		await flush();
		expect(panel.getByRole('status').textContent).toContain('Verify the backup and database upgrade');
		expect(panel.getByRole('status').textContent).toContain('Portfolio capacity and execution status unknown');
	});

	it('marks journal results as preliminary until the scanner migration is present', async () => {
		const data = snapshot();
		data.runtime = {api: 'abc', daemon: 'abc', disk: 'abc', api_matches_disk: true, daemon_matches_disk: true, scanner_receipts: false};
		vi.mocked(getPortfolio).mockResolvedValueOnce(data);
		const panel = render(PortfolioBudgetStrip, {network: 'testnet'});
		await flush();
		expect(panel.getByRole('alert').textContent).toContain('preliminary evaluations');
	});

	it('warns about a different running execution revision and keeps the owner visible', async () => {
		const data = snapshot();
		data.runtime = {api: 'abc', daemon: 'def', disk: 'abc', api_matches_disk: true, daemon_matches_disk: false};
		vi.mocked(getPortfolio).mockResolvedValueOnce(data);
		const panel = render(PortfolioBudgetStrip, {network: 'testnet'});
		await flush();
		const alert = panel.getByRole('alert');
		expect(alert.textContent).toContain('Execution code changed since startup');
		expect(alert.textContent).toContain('Review the daemon');
		expect(alert.textContent).toContain('Daemon def');
		expect(panel.getByText(/Owner/)).toBeTruthy();
	});

	it('shares one read, hides stale headroom, recovers on reconnect and clears on auth loss', async () => {
		vi.mocked(getPortfolio).mockResolvedValueOnce(snapshot())
			.mockRejectedValueOnce(new Error('timeout'))
			.mockResolvedValueOnce(snapshot())
			.mockRejectedValueOnce(new ApiError(403, 'no access'));
		const panel = render(PortfolioBudgetStrip, {network: 'testnet'});
		render(PortfolioBudgetStrip, {network: 'mainnet'});
		await flush();
		expect(getPortfolio).toHaveBeenCalledTimes(1);
		expect(panel.getByTestId('portfolio-room').textContent).toBe('$41.20');
		expect(panel.getByText(/4.12% of equity/)).toBeTruthy();
		expect(panel.getByText(/Account network changed/)).toBeTruthy();
		window.dispatchEvent(new CustomEvent('forven:event', {detail: {event: 'trade'}}));
		await vi.advanceTimersByTimeAsync(801);
		expect(panel.getByTestId('portfolio-room').textContent).toBe('Unknown');
		expect(panel.getByText(/Showing the last received/)).toBeTruthy();
		await fireEvent.click(panel.getByRole('button', {name: 'Refresh'}));
		await vi.advanceTimersByTimeAsync(801);
		expect(panel.getByTestId('portfolio-room').textContent).toBe('$41.20');
		window.dispatchEvent(new Event('forven:reconnected'));
		await vi.advanceTimersByTimeAsync(801);
		expect(panel.queryByTestId('portfolio-room')).toBeNull();
		expect(panel.queryByText('$8.00')).toBeNull();
		expect(panel.getAllByText(/Operator access required/)).toHaveLength(2);
	});

	it('expires a hung poll and ignores a late response from a previous subscription', async () => {
		const store = createPortfolioStore();
		let resolve!: (result: PortfolioSnapshot) => void;
		vi.mocked(getPortfolio).mockResolvedValueOnce(snapshot())
			.mockReturnValueOnce(new Promise(done => resolve = done))
			.mockImplementationOnce(async () => ({...snapshot(), scope_id: 'next'}));
		const seen: PortfolioState[] = [];
		const unsub = store.subscribe(value => seen.push(value));
		await vi.advanceTimersByTimeAsync(46_000);
		expect(seen.at(-1)).toMatchObject({stale: true, error: 'Refresh overdue.'});
		unsub();
		const cancel = store.subscribe(value => seen.push(value));
		await flush();
		resolve(snapshot());
		await flush();
		expect(seen.at(-1)).toMatchObject({stale: false, value: {scope_id: 'next'}});
		cancel();
	});

	it('does not renew current headroom on a cached snapshot and recovers on a fresh read', async () => {
		const cached = snapshot();
		vi.mocked(getPortfolio).mockResolvedValue(cached);
		const panel = render(PortfolioBudgetStrip, { network: 'testnet' });
		await flush();
		expect(panel.getByTestId('portfolio-room')).toHaveTextContent('$41.20');
		await vi.advanceTimersByTimeAsync(46_000);
		expect(getPortfolio).toHaveBeenCalledTimes(3);
		expect(panel.getByTestId('portfolio-room')).toHaveTextContent('Unknown');
		vi.mocked(getPortfolio).mockResolvedValueOnce(snapshot());
		await fireEvent.click(panel.getByRole('button', { name: 'Refresh' }));
		await vi.advanceTimersByTimeAsync(801);
		expect(panel.getByTestId('portfolio-room')).toHaveTextContent('$41.20');
	});

	it('withholds capacity on expired, future-dated and incomplete wallet responses', async () => {
		const current = snapshot();
		const store = createPortfolioStore();
		vi.mocked(getPortfolio)
			.mockResolvedValueOnce({ ...current, as_of_ms: Date.now() - 50_000 })
			.mockResolvedValueOnce({ ...current, as_of_ms: Date.now() + 60_000 })
			.mockResolvedValueOnce({ ...current, scope: { ...current.scope, wallet: '' } })
			.mockResolvedValueOnce(current);
		const seen: PortfolioState[] = [];
		const unsub = store.subscribe(value => seen.push(value));
		await flush();
		for (let i = 0; i < 3; i++) {
			expect(seen.at(-1)).toMatchObject({ stale: true, loading: false });
			store.refresh();
			await vi.advanceTimersByTimeAsync(801);
		}
		expect(seen.at(-1)).toMatchObject({ stale: false, value: current });
		unsub();
	});

	it('rejects out-of-order or simulation snapshots on the monitoring surface', async () => {
		const first = snapshot();
		vi.mocked(getPortfolio).mockResolvedValueOnce(first)
			.mockResolvedValueOnce({...first, snapshot_id: 'past', as_of_ms: first.as_of_ms - 1})
			.mockResolvedValueOnce({...first, snapshot_id: 'fake', mode: 'replay'});
		const store = createPortfolioStore();
		const results: PortfolioState[] = [];
		const unsub = store.subscribe(value => results.push(value));
		await flush();
		for (let i = 0; i < 2; i++) {
			store.refresh();
			await vi.advanceTimersByTimeAsync(801);
			expect(results.at(-1)).toMatchObject({stale: true, value: { snapshot_id: 's1' }});
		}
		unsub();
	});

	it('never shows a pinned decision from another wallet, execution mode or run', async () => {
		for (const change of [{scope_id: 'elsewhere'}, {mode: 'replay'}, {run_id: 'other'}]) {
			vi.mocked(getReceipt).mockResolvedValueOnce({
				mode: 'observe', scope_id: 'expected', run_id: 'scanner', decision: {decision_id: 'id'}, ...change
			} as Receipt);
			const view = render(AllocationReceipt, {
				decisionId: 'id', mode: 'observe', scopeId: 'expected', linkParams: {run_id: 'scanner'}, closeHref: '/risk'
			});
			await flush();
			expect(view.getByRole('alert').textContent).toContain('different portfolio');
			view.unmount();
		}
	});

	it('distinguishes venue usage, local commitments, reserves and unknown wallet room', async () => {
		const data = snapshot();
		const wallet = {
			book: 'long', equity_usd: '100', reported_margin_usd: '20.05', local_margin_usd: '27.19',
			charged_usd: '27.19', limit_usd: '80', remaining_usd: '52.81'
		};
		data.scope.network = 'mainnet';
		data.reconciled_ms = null;
		data.wallets = [wallet, {...wallet, book: 'master', remaining_usd: null}];
		const panel = render(ExposureBreakdown, { data });
		expect(panel.getByText('Margin by wallet')).toBeTruthy();
		expect(panel.getByText(/Verified reconciliation Unknown/)).toBeTruthy();
		expect(panel.getByText(/Position display updates alone/)).toBeTruthy();
		expect(panel.getAllByText('$20.05')).toHaveLength(2);
		expect(panel.getAllByText('$27.19')).toHaveLength(2);
		expect(panel.getByText('$52.81')).toBeTruthy();
		expect(panel.getByText('Reserve')).toBeTruthy();
		await panel.rerender({data, stale: true});
		expect(panel.queryByText('$52.81')).toBeNull();
		await panel.rerender({data: {...data, available: false}, stale: false});
		expect(panel.queryByText('$52.81')).toBeNull();
	});

	it('hides daily and drawdown capacity on stale telemetry', async () => {
		const data = snapshot();
		const panel = render(ExposureBreakdown, { data });
		expect(panel.getByText('$5.00')).toBeTruthy();
		expect(panel.getByText('$15.00')).toBeTruthy();
		await panel.rerender({data, stale: true});
		expect(panel.queryByText('$5.00')).toBeNull();
		expect(panel.queryByText('$15.00')).toBeNull();
	});
});


it('opens the last decision for repeated live sizing refusals without implying a fill', () => {
	const event = {
		kind: 'entry_refused' as const, strategy_id: 'S101', at: '2026-12-23T03:00:00Z',
		reason: 'below_minimum', count: 4, portfolio_decision_id: 'receipt1'
	};
	const live = render(DeskJournalList, { props: { mode: 'live', events: [event] } });
	expect(live.getByText('Entry refused ×4')).toBeTruthy();
	expect(live.getByText(/The allowed size is below the exchange minimum/)).toBeTruthy();
	expect(live.getByRole('link', { name: 'Latest sizing receipt' }).getAttribute('href')).toBe(receiptLink('receipt1'));
	live.unmount();
	const paper = render(DeskJournalList, { props: { mode: 'paper', events: [event] } });
	expect(paper.queryByRole('link', { name: /sizing receipt/i })).toBeNull();
});

it('separates strategy loss from shared capital with no second spending limit', async () => {
	const data = snapshot();
	vi.mocked(getPortfolio).mockResolvedValueOnce(data);
	const view = render(PortfolioBudgetStrip, { network: 'testnet', shared: true, compact: true });
	await flush();
	const detail = view.getByTestId('pool-stop-detail');
	expect(detail.textContent).toContain('Entry to strategy stops');
	expect(detail.textContent).toContain('$8.00');
	expect(detail.textContent).toContain('stressed loss');
	expect(view.container.textContent).toContain('Checked per order');
	expect(view.container.textContent).not.toMatch(/Probation|Stop budget left|\$41.20/);
	expect(view.queryByTestId('portfolio-room')).toBeNull();
});

it('keeps real entry holds and runtime warnings visible with the pool', async () => {
	const data = snapshot();
	data.entry_permission = 'held';
	data.reasons = ['position_mismatch'];
	data.runtime = {api: 'a', daemon: 'b', disk: 'a', api_matches_disk: true, daemon_matches_disk: false, scanner_receipts: true};
	vi.mocked(getPortfolio).mockResolvedValueOnce(data);
	const view = render(PortfolioBudgetStrip, {network: 'testnet', shared: true});
	await flush();
	expect(view.container.textContent).toContain('Held');
	expect(view.container.textContent).not.toContain('Checked per order');
	expect(view.getByRole('alert').textContent).toContain('Execution code changed');
	expect(view.getByTestId('pool-stop-detail').textContent).not.toContain('$8.00');
	await view.rerender({alertsOnly: true});
	expect(view.queryByTestId('portfolio-budget')).toBeNull();
	expect(view.getByText('Entries held for review.')).toBeVisible();
	expect(view.getByText('Execution code changed since startup')).toBeVisible();
});

it('surfaces unverified protection after a known hold until access is denied', async () => {
	const data = snapshot();
	data.entry_permission = 'held';
	data.exit_health = 'review';
	vi.mocked(getPortfolio).mockResolvedValueOnce(data)
		.mockRejectedValueOnce(new ApiError(503, 'Portfolio evidence unavailable'))
		.mockRejectedValueOnce(new ApiError(403, 'Operator access was refused'));
	const view = render(PortfolioBudgetStrip, { network: 'testnet', compact: true, alertsOnly: true });
	await flush();
	expect(view.getByText('Exits need review.')).toBeVisible();
	await vi.advanceTimersByTimeAsync(20_000);
	expect(view.getByText('Current portfolio status unavailable.')).toBeVisible();
	expect(view.getByText('Last report flagged exits for review.')).toBeVisible();
	await vi.advanceTimersByTimeAsync(20_000);
	expect(getPortfolio).toHaveBeenCalledTimes(3);
	expect(view.queryByText('Last report flagged exits for review.')).toBeNull();
});
