import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { ForvenRiskStatus } from '$lib/api';
import type { DeskFill } from '$lib/api/desk';
import type { PaperTradingSession } from '$lib/api/paper';
import DeskPortfolioRisk from '$lib/components/trading/desk/DeskPortfolioRisk.svelte';
import DeskPositionCard from '$lib/components/trading/desk/DeskPositionCard.svelte';
import DeskStrategyRail from '$lib/components/trading/desk/DeskStrategyRail.svelte';
import { liveUnrealizedUsd } from '$lib/utils/livePnl';
import { exposureOf, liveBudget, rankedRows, realizedCurve, strategyValue } from '$lib/utils/tradingDesk/portfolio';
import { buildRows, statsByStrategy } from '$lib/utils/tradingDesk/rows';

const long = { id: 'a', side: 'long', size: 2, symbol: 'BTC/USDT', entry_price: 90, stop_loss_price: 95 };
const short = { id: 'b', side: 'short', size: 3, symbol: 'ETH/USDT', entry_price: 42, stop_loss_price: 43 };
const session = {
	id: 'a', strategy_id: 'S00001', strategy_name: 'Alpha', symbol: 'BTC/USDT', timeframe: '1h',
	current_price: 100, position: long, positions: [long, short],
};
function close(strategy_id: string, day: string, net_pnl_usd: number | null) {
	return { strategy_id, status: 'CLOSED', closed_at: day + 'T12:00:00Z', net_pnl_usd } as DeskFill;
}
function rows(fills: DeskFill[] = [], overrides = {}, prices: Record<string, number> = { BTC: 100, ETH: 40 }) {
	return buildRows({
		mode: 'live', fleet: null, prices, stats: statsByStrategy(fills), now: Date.now(),
		sessions: [
			{ ...session, ...overrides },
			{ ...session, id: 'b', strategy_id: 'S00002', strategy_name: 'Beta', position: null, positions: [] },
		] as unknown as PaperTradingSession[],
	});
}

afterEach(cleanup);

it('combines reconstructed closes and current open legs once, keeping the account curve verified', () => {
	const fill: DeskFill = {
		...close('S00001', '2026-10-02', null), measurement_status: 'unavailable', opened_at: '2026-10-01T12:00:00Z',
		reconstruction: { method: 'shared', exit_price: 17, gross_usd: -2.9, fees_usd: 0.12,
			funding_credit_usd: 0.02, exit_time_ms: Date.parse('2026-10-02T12:00:00Z'), daily_allocation: true, estimated_pnl_usd: -3 },
	};
	const data = rows([fill, close('S00002', '2026-10-02', 25)]);
	const row = data[0];
	expect(strategyValue(row, 'open')).toBe(26);
	expect(strategyValue(row, 'total')).toBe(23);
	expect(strategyValue(row, 'drawdown')).toBe(3);
	expect(row.display?.perf.curve.map(point => point.value)).toEqual([0, -3, 23]);
	expect(rankedRows(data, 'total', false)[0].sid).toBe(row.sid);
	expect(realizedCurve(data)).toEqual([]);
	const missingMark = rows([fill], {}, { ETH: 0 })[0];
	expect(strategyValue(missingMark, 'total')).toBeNull();
	expect(strategyValue(missingMark, 'drawdown')).toBeNull();
	expect(strategyValue(missingMark, 'win')).toBe(0);
});

describe('portfolio risk', () => {
	it('matches dashboard P&L per fill even when the snapshot repeats the wallet total', () => {
		const trades = [
			{ asset: 'DOGE', direction: 'short', size: 554, fill_entry_price: 0.04612 },
			{ asset: 'DOGE', direction: 'short', size: 500, fill_entry_price: 0.04967 },
			{ asset: 'DOGE', direction: 'short', size: 1000, fill_entry_price: 0.04977 },
		];
		const sessions = trades.map((trade, i) => ({
			...session, strategy_id: String(i), symbol: 'DOGE/USDT', current_price: 0.0463, positions: [],
			position: {
				id: String(i), side: trade.direction, size: trade.size, entry_price: trade.fill_entry_price,
				current_price: 0.0463, unrealized_pnl: 5.17, stop_loss_price: 0.04889,
			},
		})) as unknown as PaperTradingSession[];
		for (const DOGE of [0.04627, 0.0464]) {
			const prices = { DOGE };
			const data = buildRows({ mode: 'live', sessions, prices, stats: new Map(), fleet: null, now: Date.now() });
			const dashboard = trades.map(t => liveUnrealizedUsd(t, prices));
			expect(data.map(row => row.openPnl)).toEqual(dashboard);
			expect(data.map(row => row.perf.open)).toEqual(dashboard);
			expect(data[0].legMath[0]?.r).toBeLessThan(0);
			if (DOGE === 0.04627) {
				render(DeskPositionCard, { props: {
					mode: 'live', asset: 'DOGE', timeframe: '4h', leg: data[0].legs[0], math: data[0].legMath[0],
				} });
				const card = screen.getByTestId('desk-position-card');
				expect(card.textContent).toContain('−$0.08');
				expect(card.textContent).toContain('−$1.53');
			}
		}
	});

	it('counts the primary leg once and uses the correct mark for each asset and a profitable stop', () => {
		const result = exposureOf(rows());
		expect(result).toMatchObject({ long: 200, short: 120, gross: 320, net: 80, count: 2, stops: 2, toStops: 19 });
		expect(result?.assets).toEqual(new Map([['BTC', 200], ['ETH', -120]]));
	});
	it('withholds risk when there is no stop and suppresses exposure for missing marks or uncertain fills', () => {
		expect(exposureOf(rows([], { positions: [long, { ...short, stop_loss_price: null }] })))
			.toMatchObject({ stops: 1, toStops: null });
		expect(exposureOf(rows([], {}, { ETH: 0 }))).toBeNull();
		expect(exposureOf(rows([], { pending_close_reconcile: true }))).toBeNull();
		expect(exposureOf(rows([], { positions: [long, { ...short, size: 0 }] }))).toBeNull();
	});
	it('uses the corresponding pool limits and never substitutes a slot budget when stress is unknown', () => {
		const budget = { total_open_risk_usd: 40, total_open_risk_limit_usd: 200 };
		const pool = { active: true, normal_risk_used_usd: 30, total_risk_limit_usd: 100 };
		const risk = (extra = {}) => ({ portfolio_budget_live: { ...budget, ...extra } } as ForvenRiskStatus);
		expect(liveBudget(risk()).percent).toBe(20);
		expect(liveBudget(risk({ shared_pool: pool })).percent).toBe(30);
		expect(liveBudget(risk({ shared_pool: { ...pool, stress_error: 'incomplete' } })).percent).toBeNull();
		expect(liveBudget(risk({ available: false })).percent).toBeNull();
	});
	it('shows the signed effect of parallel price moves without implying a shared paper limit', async () => {
		render(DeskPortfolioRisk, { props: { book: exposureOf(rows()), mode: 'paper', risk: null, readOnly: false } });
		await fireEvent.click(screen.getByRole('button', { name: /Stress test/ }));
		expect(screen.getByTestId('desk-stress').textContent).toContain('−$4.00');
		await fireEvent.click(screen.getByRole('button', { name: '+10%' }));
		expect(screen.getByTestId('desk-stress').textContent).toContain('+$8.00');
		expect(screen.getByTestId('desk-portfolio-risk').textContent).toContain('independent paper books');
	});
});

describe('lifetime strategy metrics', () => {
	const fills = [close('S00001', '2025-02-01', 50), close('S00002', '2026-04-02', 6), close('S00001', '2026-05-03', -10)];
	it('combines realized and open only in total P&L and orders the closed history across strategies', () => {
		const data = rows(fills);
		expect(strategyValue(data[0], 'total')).toBe(66);
		expect(strategyValue(data[0], 'win')).toBe(0.5);
		expect(strategyValue(data[0], 'factor')).toBe(5);
		expect(realizedCurve([...data, data[0]])).toEqual(realizedCurve(data));
		expect(realizedCurve(data).map(point => point.value)).toEqual([0, 50, 56, 46]);
	});
	it('keeps unmeasured results last in either direction', () => {
		const data = rows([...fills, close('S00001', '2026-06-01', null)]);
		expect(realizedCurve(data)).toEqual([]);
		for (const descending of [true, false]) {
			expect(rankedRows(data, 'total', descending)[1].sid).toBe('S00001');
		}
	});
	it('ranks and searches the rendered strategy list', async () => {
		render(DeskStrategyRail, { props: { mode: 'live', rows: rows(fills) } });
		const sort = screen.getByRole('button', { name: /Total P&L/ });
		await fireEvent.click(sort);
		expect(screen.getAllByTestId('desk-rail-result')[0].textContent).toContain('+$66.00');
		await fireEvent.click(sort);
		expect(screen.getAllByTestId('desk-rail-result')[0].textContent).toContain('+$6.00');
		await fireEvent.input(screen.getByRole('searchbox'), { target: { value: 'S00001' } });
		expect(screen.getByTestId('desk-rail-item').textContent).toContain('S00001');
	});
});
