import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { LiveFleet, LiveFleetStrategy } from '$lib/api/dashboard';
import type { DeskFill, DeskMode, JournalEvent } from '$lib/api/desk';
import type { PaperTradingSession } from '$lib/api/paper';
import DeskAccountStrip from '$lib/components/trading/desk/DeskAccountStrip.svelte';
import DeskDailyBars from '$lib/components/trading/desk/DeskDailyBars.svelte';
import DeskExpectationPanel from '$lib/components/trading/desk/DeskExpectationPanel.svelte';
import DeskFillsTable from '$lib/components/trading/desk/DeskFillsTable.svelte';
import DeskJournalList from '$lib/components/trading/desk/DeskJournalList.svelte';
import DeskPerformance from '$lib/components/trading/desk/DeskPerformance.svelte';
import DeskStrategyPerformance from '$lib/components/trading/desk/DeskStrategyPerformance.svelte';
import DeskStrategyRail from '$lib/components/trading/desk/DeskStrategyRail.svelte';
import { strategyValue } from '$lib/utils/tradingDesk/portfolio';
import { fillRows } from '$lib/utils/tradingDesk/fills';
import { buildRows, statsByStrategy } from '$lib/utils/tradingDesk/rows';
import { checkHistory, closeBreakdown, expectation, statsFor } from '$lib/utils/tradingDesk/stats';

const now = Date.parse('2026-10-19T15:00:00Z');
const session = {
	id: 's1', strategy_id: 'S1', strategy_name: 'breakout', timeframe: '4h', symbol: 'ETH/USDT',
	initial_capital: 10_000, capital: 10_091, leverage: 1, status: 'watching',
} as PaperTradingSession;
const measured = {
	id: 'a', strategy_id: 'S1', asset: 'ETH', direction: 'long', status: 'CLOSED',
	opened_at: '2026-10-19T08:00:00Z', closed_at: '2026-10-19T10:00:00Z',
	slice_usd: 100, costs_usd: 0.1, net_pnl_usd: 12, close_reason: 'signal',
	measurement_status: 'complete',
} as DeskFill;
const unverified: DeskFill = {
	...measured, id: 'b', net_pnl_usd: null, costs_usd: null, measurement_status: 'unavailable',
};
const zero: DeskFill = { ...measured, id: 'c', net_pnl_usd: 0 };
const partial = {
	measurement_status: 'partial', measured_count: 1, incomplete_count: 1, measured_net_pnl_usd: 12,
	closed: 2, net_pnl_usd: null, wins: 1, losses: 0, win_rate: null, profit_factor: null,
} as const;

function rowFor(mode: DeskMode, fills: DeskFill[], trades?: Partial<LiveFleetStrategy['trades']>) {
	const fleet = {
		strategies: [{
			strategy_id: 'S1', state: 'watching', blocked_entries: { count: 0 }, trades,
			backtest_oos: { win_rate: 0.5, total_trades: 100, backtest_months: 12 },
		}],
	} as LiveFleet;
	return buildRows({ mode, sessions: [session], fleet, stats: statsByStrategy(fills), prices: {}, now, sliceUsd: 100 })[0];
}

afterEach(cleanup);

describe('closed net coverage on the trading desk', () => {
	it.each(['paper', 'live'] as const)('withholds full %s returns, rates and verdicts on a partial sample', (mode) => {
		const row = rowFor(mode, [measured, unverified]);
		expect(row.stats).toMatchObject({
			n: 2, wins: 1, losses: 0, net: null, measuredNet: 12, coverage: '1 of 2 closes measured',
			costs: null, best: null, worst: null, avgPctOfCapital: null, timeline: [], cumulative: [],
		});
		expect(row.perf).toMatchObject({
			trades: 2, realized: null, total: null, returnPct: null, winRate: null, balance: null,
			curve: [], maxDrawdown: null, maxDrawdownPct: null,
		});
		expect(row.expectation).toBeNull();
	});

	const reconstructed: DeskFill = { ...unverified, net_gap: 'exit_order', reconstruction: {
		method: 'shared', exit_price: 17, gross_usd: -2.9, fees_usd: 0.12, funding_credit_usd: 0.02,
		exit_time_ms: now, daily_allocation: true, estimated_pnl_usd: -3,
	} };

	it('shows estimates in each live row and its details automatically, marking any missing close', () => {
		const fills = [measured, reconstructed, { ...unverified, id: 'missing' }];
		const row = rowFor('live', fills);
		render(DeskStrategyRail, { mode: 'live', rows: [row] });
		render(DeskStrategyPerformance, { mode: 'live', row });
		expect(screen.queryByRole('combobox', { name: 'Strategy results' })).toBeNull();
		for (const id of ['desk-rail-result', 'desk-performance-total']) {
			expect(screen.getByTestId(id).textContent).toContain('≈+$9.00');
		}
		for (const id of ['desk-rail-item', 'desk-strategy-performance']) {
			const text = screen.getByTestId(id).textContent;
			for (const value of ['2/3', '4.00', '$3.00']) {
				expect(text).toContain(value);
			}
		}
		expect(screen.getByTestId('desk-rail-item').textContent).toContain('50.0%');
		expect(screen.getByTestId('desk-rail-item').textContent).not.toMatch(/verified|estimated|Partial/);
		expect(screen.getByTestId('desk-rail-result').title).toContain('1 verified · 1 estimated · 1 missing');
		expect(screen.getByTestId('desk-strategy-performance')).toHaveTextContent('Partial · 1 verified · 1 estimated · 1 missing');
		expect(row.display?.stats.costs).toBeCloseTo(0.2);
		expect(row.display?.stats.timeline.at(-1)).toEqual({ time: now, cum: 9 });
		expect(row.stats).toMatchObject({ measuredCount: 1, net: null, measuredNet: 12 });
		expect(row.perf.total).toBeNull();
		expect(row.expectation).toBeNull();
		expect(reconstructed).toMatchObject({ net_pnl_usd: null, costs_usd: null, closed_at: measured.closed_at });
		render(DeskFillsTable, { mode: 'live', fills });
		expect(screen.queryByRole('checkbox', { name: /Reconstructed closes only/ })).toBeNull();
		const table = screen.getByTestId('desk-fills').textContent;
		for (const part of ['+$12.00', 'Est. −$3.00', 'Shared exit', 'Est. funding']) expect(table).toContain(part);
	});

	it('keeps cooldown details and estimate counts out of the live table', () => {
		const row = rowFor('live', [measured, reconstructed], partial);
		const message = 'Failed-open cooldown for S1. Wait 5 minutes before retrying.';
		row.state = 'blocked';
		row.session = { ...row.session, status: 'blocked', blocked_reason: message };
		render(DeskStrategyRail, { mode: 'live', rows: [row] });
		const item = screen.getByTestId('desk-rail-item');
		expect(item).toHaveTextContent('Blocked');
		expect(item.textContent).not.toMatch(/cooldown|verified|estimated|retrying/);
		expect(item).toHaveAccessibleDescription(expect.stringContaining(message));
		expect(screen.getByTitle(message)).toHaveTextContent('Blocked');
		expect(screen.getByTestId('desk-rail-result')).toHaveTextContent('≈+$9.00');
		expect(screen.getByTestId('desk-rail-result').title).toContain('1 verified · 1 estimated');
	});

	it('keeps estimates out of paper, inconsistent history and verified results', () => {
		const fills = [measured, reconstructed];
		const live = rowFor('live', fills, partial);
		expect(strategyValue(live, 'total')).toBe(9);
		expect(live.display?.missing).toBe(0);
		for (const row of [rowFor('paper', fills), rowFor('live', fills, { ...partial, closed: 3 })]) {
			expect(row.display).toBeUndefined();
			expect(strategyValue(row, 'total')).toBeNull();
		}
		const verified = rowFor('live', [{ ...measured, reconstruction: reconstructed.reconstruction }]);
		expect(verified.display).toBeUndefined();
		expect(strategyValue(verified, 'total')).toBe(12);
	});

	it('keeps a measured zero separate from an unverified close or no closes', () => {
		const empty = rowFor('live', [{ ...unverified, status: 'OPEN' }]);
		expect(empty.stats).toMatchObject({ n: 0, coverage: '', measuredNet: null });
		expect(empty.expectation?.headline).toBe('no live trades yet');
		const flat = rowFor('live', [zero]);
		expect(flat.stats).toMatchObject({ n: 1, net: 0, measuredNet: 0, wins: 0, losses: 0, coverage: '' });
		expect(flat.perf).toMatchObject({ winRate: 0, returnPct: 0, total: 0 });
		expect(flat.expectation).not.toBeNull();
		for (const fill of [unverified, { ...unverified, net_pnl_usd: 55 }, { ...measured, net_pnl_usd: Number.NaN }]) {
			expect(statsFor([fill])).toMatchObject({
				n: 1, wins: 0, losses: 0, net: null, measuredNet: null, coverage: 'Net unavailable',
			});
			expect(fillRows([fill]).find((row) => row.kind === 'close')?.netPnl).toBeNull();
		}
	});

	it('does not turn a partial fleet score or a capped fill page into a complete lifetime result', () => {
		for (const trades of [partial, { closed: 1, net_pnl_usd: null }, { closed: 2, net_pnl_usd: 15 }]) {
			const row = rowFor('live', [measured], trades);
			expect(row.stats.coverage).toBeTruthy();
			expect(row.perf.total).toBeNull();
			expect(row.expectation).toBeNull();
		}
	});

	it('only uses a capped page when the complete strategy close count is confirmed', () => {
		const stats = statsFor([measured]);
		const complete = { closed: 1, net_pnl_usd: 12, measurement_status: 'complete' } as LiveFleetStrategy['trades'];
		for (const state of ['loading', 'unavailable', 'truncated'] as const) {
			expect(checkHistory(stats, undefined, state)).toMatchObject({ net: null, historyGap: true });
		}
		expect(checkHistory(stats, complete, 'truncated')).toMatchObject({ net: 12, historyGap: false });
		expect(checkHistory(stats, complete, 'unavailable')).toMatchObject({ net: null, historyGap: true });
		expect(rowFor('live', [measured, unverified], partial).stats).toMatchObject({
			net: null, measuredNet: 12, historyGap: false,
		});
	});

	it('requires an actual backtest win rate for a performance comparison', () => {
		const row = rowFor('live', [measured]);
		const backtest = row.fleet!.backtest_oos!;
		const input = { stats: row.stats, now, since: now, mode: 'live' as const };
		expect(expectation({ ...input, backtest: { ...backtest, win_rate: null } })).toBeNull();
		expect(expectation({ ...input, backtest: { ...backtest, win_rate: 0 } })?.expectedWins).toBe(0);
	});

	it('marks unavailable rows in the fills and journal while still showing a measured zero', () => {
		const fills = [{ ...unverified, net_pnl_usd: 55 }, zero];
		render(DeskFillsTable, { mode: 'live', fills });
		render(DeskJournalList, { props: {
			mode: 'live', events: fills.map((fill) => ({
				...fill, kind: 'closed', at: fill.closed_at, trade_id: fill.id,
			} as JournalEvent)),
		} });
		for (const key of ['desk-journal', 'desk-fills']) {
			const text = screen.getByTestId(key).textContent;
			expect(text).toContain('Net unavailable');
			expect(text).toContain('$0.00');
			expect(text).not.toContain('$55.00');
		}
	});

	it('keeps gross fill moves separate from verified net and never ranks a partial total', () => {
		const legacy: DeskFill = { ...unverified, net_gap: 'exit_order', recorded_fill_pnl_usd: -3, gross_pnl_usd: 999 };
		const row = rowFor('live', [measured, legacy], partial);
		render(DeskStrategyRail, { mode: 'live', rows: [row] });
		render(DeskFillsTable, { mode: 'live', fills: [legacy] });
		const text = screen.getByTestId('desk-rail-result').title;
		expect(text).toContain('Net +$12.00 (1/2) · Gross −$3.00 (1/2)');
		expect(text).toContain('Exit order ID missing');
		expect(screen.getByTestId('desk-fills').textContent).toContain('Gross −$3.00');
		expect(screen.getByTestId('desk-rail-result').textContent?.trim()).toBe('—');
		expect(document.body.textContent).not.toMatch(/999|\$9\.00/);
		expect(closeBreakdown(checkHistory(row.stats, undefined, 'truncated'))).toBeNull();
		expect(closeBreakdown(statsFor([{ ...unverified, net_gap: 'carried' }]))?.amounts).toBe('');
	});

	it('shows coverage on the rail, details and comparison panel without awarding wins or a verdict', () => {
		const row = rowFor('paper', [measured, unverified]);
		render(DeskStrategyRail, { mode: 'paper', rows: [row] });
		render(DeskStrategyPerformance, { mode: 'paper', row });
		render(DeskExpectationPanel, { mode: 'paper', row });
		expect(screen.getByTestId('desk-rail-item').textContent).toContain('1 of 2 closes measured');
		expect(screen.getByTestId('desk-performance-total').textContent).toBe('—');
		expect(screen.getByTestId('desk-strategy-performance').textContent).toContain('Measured net +$12.00');
		expect(screen.getByText('Comparison unavailable')).toBeTruthy();
		expect(document.body.textContent).not.toMatch(/of \d+ won|On track|No backtest|\+\$91/);
	});

	it('labels partial windows and withholds paper book rankings and rates', () => {
		const fleet = { realized: { '7d': partial, '30d': partial, all: partial } } as unknown as LiveFleet;
		render(DeskAccountStrip, { mode: 'paper', fleet, sessions: [session] });
		const text = screen.getByTestId('desk-account').textContent;
		expect(text).toContain('1 of 2 closes measured');
		expect(text).not.toMatch(/Best|Worst|1 wins|\$10,091|\+\$91/);
	});

	it('retains a complete flat window alongside a partial window and a window without closes', () => {
		const fleet = { realized: {
			'7d': { closed: 0, measurement_status: 'no_closes', net_pnl_usd: 0 },
			'30d': { closed: 1, measurement_status: 'complete', net_pnl_usd: 0 },
			all: { ...partial, net_pnl_usd: 12 },
		} } as unknown as LiveFleet;
		render(DeskAccountStrip, { mode: 'live', fleet, openPnl: null });
		const text = screen.getByTestId('desk-account').textContent;
		expect(text).toContain('1 of 2 closes measured');
		expect(text?.match(/\$0\.00/g)).toHaveLength(1);
		expect(text).not.toContain('+$12.00');
	});

	it('withholds the incomplete all-time curve, daily total, ranking and per-reason total', () => {
		const fills = [measured, unverified];
		const row = rowFor('live', fills);
		render(DeskPerformance, {
			mode: 'live', rows: [row], fills, now, equity: { ...partial, base: 100, curve: [] },
		});
		expect(screen.getByTestId('desk-performance-board').textContent).toContain('1 of 2 closes measured');
		expect(screen.getByTestId('desk-performance').textContent).not.toMatch(/\+\$12\.00|100%|The whole account/);
		const daily = screen.getByRole('img', { name: /Realized P&L per day/ });
		expect(daily.getAttribute('aria-label')).toContain('1 of 2 closes measured');
		expect(daily.querySelector('rect')).toBeNull();
	});

	it('shows measured breakeven on its own day even if another day is unmeasured', () => {
		render(DeskDailyBars, {
			fills: [zero, { ...unverified, closed_at: '2026-10-18T09:00:00Z' }], now,
		});
		const bars = screen.getByRole('img');
		expect(bars.querySelectorAll('rect')).toHaveLength(1);
		expect(bars.querySelector('rect title')?.textContent).toContain('$0.00 over 1 trade');
		expect(bars.getAttribute('aria-label')).not.toContain('total $0.00');
	});
});
