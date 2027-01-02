import { describe, expect, it } from 'vitest';
import type { LiveFleet } from '$lib/api/dashboard';
import { parseRealized } from '$lib/api/netMeasurement';
import { parseCoinBreakdown } from '$lib/api/multiCoin';
import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
import { forwardIndex, liveTotals } from '$lib/utils/forge/forward';
import { bookStats, paperEquityPath } from '$lib/utils/strategyContainer/ladder';

describe('measured net risk and performance displays', () => {
	it('withholds contradictory amounts without hiding a measured zero', () => {
		expect(measuredNet({ net_pnl_usd: 0, measurement_status: 'complete' })).toBe(0);
		expect(measuredNet({ net_pnl_usd: 30, measurement_status: 'unavailable' })).toBeNull();
		expect(measuredNet({ net_pnl_usd: 8, incomplete_count: 1 })).toBeNull();
		expect(measuredNet({ net_pnl_usd: Number.POSITIVE_INFINITY })).toBeNull();
		expect(coverageNote({ measurement_status: 'complete' })).toBe('');
	});

	it('preserves incomplete paper totals through normalization', () => {
		const raw = { coin: 'BTC', closed_count: 3, measurement_status: 'partial', measured_count: 2,
			incomplete_count: 1, measured_net_pnl_usd: -4, realized_pnl_usd: null };
		for (const row of [parseRealized(raw), parseCoinBreakdown([raw])[0]]) {
			expect(row).toMatchObject({ measured_count: 2, incomplete_count: 1, realized_pnl_usd: null,
				measured_net_pnl_usd: -4, measurement_status: 'partial' });
			expect(coverageNote(row)).toBe('2 of 3 closes measured');
		}
		expect(parseRealized({ realized_pnl_usd: '0' }).realized_pnl_usd).toBe(0);
		expect(parseRealized({}).realized_pnl_usd).toBeNull();
	});

	it('counts only measured results in the live win rate and withholds the full sum', () => {
		const fleet = { strategies: [
			{ strategy_id: 'A', trades: { closed: 1, wins: 1, net_pnl_usd: 4, measurement_status: 'complete' } },
			{ strategy_id: 'B', trades: { closed: 3, wins: 0, measured_count: 1, incomplete_count: 2,
				measured_net_pnl_usd: -1, net_pnl_usd: null, measurement_status: 'partial' } },
		] } as unknown as LiveFleet;
		expect(liveTotals(fleet)).toMatchObject({ pnlUsd: null, closed: 4, winRate: 50, coverage: '2 of 4 closes measured' });
		expect(forwardIndex(null, fleet).get('B')).toMatchObject({ pnlUsd: null, coverage: '1 of 3 closes measured' });
	});

	it('uses the net receipt in each book and never fills a gap with a recorded gain', () => {
		const row = { execution_type: 'paper', closed_at: '2026-12-02T19:00Z', measurement_status: 'complete',
			net_pnl_usd: -1, pnl: 1, pnl_usd: 1 };
		const ignored = [{ ...row, status: 'FAILED' }, { ...row, report_included: 0 }];
		expect(bookStats([row, ...ignored], 'paper')).toMatchObject({ count: 1, pnl: -1, wins: 0 });
		expect(paperEquityPath([row, ...ignored])).toEqual([10000, 9999]);
		const missing = { ...row, measurement_status: 'unavailable', net_pnl_usd: null };
		expect(bookStats([row, missing], 'paper')).toBeNull();
		expect(paperEquityPath([row, missing])).toEqual([]);
		expect(bookStats([row, { ...missing, execution_type: 'live' }], 'paper')?.pnl).toBe(-1);
	});

	it('uses the same measured closes for Forge live rows and the book, including breakevens', () => {
		// The desk rate is 1/1 decided. Forge counts the measured flat, but excludes the missing close.
		const fleet = { strategies: [{ strategy_id: 'A', trades: {
			closed: 3, wins: 1, losses: 0, win_rate: 1, net_pnl_usd: null, measured_net_pnl_usd: 2,
			measured_count: 2, incomplete_count: 1, measurement_status: 'partial'
		} }] } as unknown as LiveFleet;
		const expected = { closed: 3, winRate: 50, coverage: '2 of 3 closes measured' };
		expect(liveTotals(fleet)).toMatchObject(expected);
		expect(forwardIndex(null, fleet).get('A')).toMatchObject(expected);
	});
});
