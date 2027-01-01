import { describe, expect, it } from 'vitest';
import type { PaperPosition, PaperTradingSession } from '$lib/api/paper';
import { buildRows } from '$lib/utils/tradingDesk/rows';
import { actionWarning } from '$lib/utils/tradingDesk/reconciliation';

const confirmed = {
	id: 'live-a', symbol: 'BTC/USDT', side: 'long', size: 2, entry_price: 100, current_price: 110,
	entry_time: '2026-09-09T00:00:00Z', unrealized_pnl: 19, unrealized_pnl_pct: 9.5,
} as PaperPosition;

function desk(positions: PaperPosition[], prices: Record<string, number>) {
	const session = {
		id: 'a', symbol: 'BTC/USDT', strategy_id: 'S1', timeframe: '1h', position: positions[0], positions,
	} as PaperTradingSession;
	return buildRows({ mode: 'live', sessions: [session], prices, fleet: null, stats: new Map(), now: Date.now() })[0];
}

describe('position evidence in the trading desk', () => {
	it('confirms edits only on the reviewed position with the requested value', () => {
		const position = { ...confirmed, stop_loss_price: 90, take_profit_price: 130, manual_pause: false };
		const before = desk([position], {}).session;
		const changed = (patch: Partial<PaperPosition>) => desk([{ ...position, ...patch }], {}).session;
		for (const [action, expected] of [
			['Stop change', { stop_loss_price: 95 }],
			['Target change', { take_profit_price: null }],
			['Auto-management', { manual_pause: true }],
		] as const) {
			expect(actionWarning(action, before, before, expected)).toMatch(/not be confirmed/);
			expect(actionWarning(action, before, changed({ id: 'other', ...expected }), expected)).toMatch(/not be confirmed/);
			expect(actionWarning(action, before, changed(expected), expected)).toBeNull();
		}
		const empty = { ...before, position: null, positions: [] };
		expect(actionWarning('Open', empty, before, { side: 'short' })).toMatch(/not be confirmed/);
		expect(actionWarning('Open', empty, before, { side: 'long' })).toBeNull();
		expect(actionWarning('Partial close', before, {
			...before, closed_size: 0.5, requested_close_size: 0.5,
		})).toMatch(/not be confirmed/);
		expect(actionWarning('Partial close', before, {
			...changed({ size: 1.5 }), closed_size: 0.5, requested_close_size: 0.5,
		})).toBeNull();
	});

	it('keeps live remainders out of paper results without promoting another leg to primary', () => {
		const live = { ...confirmed, execution_type: 'live' };
		const paper = { ...confirmed, id: 'paper', execution_type: 'paper_challenger' };
		const session = desk([live, paper], {}).session;
		const [row] = buildRows({ mode: 'paper', sessions: [session], fleet: null, prices: { BTC: 115 },
			stats: new Map(), now: Date.now() });
		expect(row.legs.map(leg => leg.id)).toEqual(['paper']);
		expect(row.legs[0].primary).toBe(false);
		expect(row.openPnl).toBe(29);
	});

	it('separates a confirmed close from a partial, ambiguous or unrelated response', () => {
		const before = desk([confirmed], { BTC: 115 }).session;
		const after = { ...before, position: null, positions: [] };
		expect(actionWarning('Close', before, after)).toBeNull();
		expect(actionWarning('Close', before, before)).toMatch(/not be confirmed/);
		expect(actionWarning('Close', before, { ...after, id: 'another' })).toMatch(/not be confirmed/);
		expect(actionWarning('Close', before, { ...after, pending_close_reconcile: true })).toMatch(/Exit pending/);
		expect(actionWarning('Partial close', before, {
			...before, closed_size: 0.2, requested_close_size: 0.5,
		})).toMatch(/0.2 of 0.5/);
		expect(actionWarning('Flip', before, after)).toMatch(/not be confirmed/);
		expect(actionWarning('Open', after, before)).toBeNull();
		expect(actionWarning('Open', after, { ...before, position: {
			...confirmed, entry_fill_unconfirmed: true,
		} })).toMatch(/Entry pending/);
	});

	it('never derives a return from requested units on an unconfirmed entry', () => {
		const pending = { ...confirmed, entry_fill_unconfirmed: true, pending_open_reconcile: true,
			unrealized_pnl: null, unrealized_pnl_pct: null, warning: 'Verify the venue.' };
		const row = desk([pending], { BTC: 200 });
		expect(row.openPnl).toBeNull();
		expect(row.legMath[0]).toBeNull();
		expect(row.legs[0].primary).toBe(true);
		expect(row.perf.open).toBe(0);
	});

	it('keeps confirmed legs visible while another market has no quote', () => {
		const absent = { ...confirmed, id: 'live-b', symbol: 'ETH/USDT', current_price: 0 };
		const row = desk([confirmed, absent], { BTC: 115 });
		expect(row.legMath[0]?.pnl).toBe(30);
		expect(row.legMath[1]).toBeNull();
		expect(row.openPnl).toBeNull();
	});

	it('never moves manual controls to a secondary leg when the primary row is incomplete', () => {
		const bad = { ...confirmed, size: 0 };
		const row = desk([bad, { ...confirmed, id: 'second' }], { BTC: 115 });
		expect(row.legs).toHaveLength(1);
		expect(row.legs[0].primary).toBe(false);
	});

	it('marks even a single live fill from its entry without carrying over the wallet offset', () => {
		expect(desk([confirmed], { BTC: 100 }).openPnl).toBe(0);
		expect(desk([confirmed], { BTC: 115 }).openPnl).toBe(30);
	});
});
