import { describe, expect, it } from 'vitest';

import { parseManagerRow, tradesPerMonth } from '../lib/utils/strategy';

describe('parseManagerRow', () => {
	it('preserves AI Drop Zone provenance and backtest readiness flags', () => {
		const row = parseManagerRow({
			id: 'S00999',
			name: 'BTC-AI_DROPZONE_WAVE-S00999',
			symbol: 'BTC',
			timeframe: '1h',
			stage: 'quick_screen',
			source: 'ai_dropzone',
			source_ref: 'btc_ai_dropzone_wave_test.py',
			has_backtest_results: false,
			created_at: '2026-03-15T00:00:00Z'
		});

		expect(row.source).toBe('ai_dropzone');
		expect(row.source_ref).toBe('btc_ai_dropzone_wave_test.py');
		expect(row.has_backtest_results).toBe(false);
	});

	it('treats best backtest ids as evidence of a completed backtest', () => {
		const row = parseManagerRow({
			id: 'S01000',
			name: 'BTC-AI_DROPZONE_WAVE-S01000',
			symbol: 'BTC',
			timeframe: '1h',
			stage: 'quick_screen',
			source: 'ai_dropzone',
			best_backtest_result_id: 'B12345',
			created_at: '2026-03-15T00:00:00Z'
		});

		expect(row.has_backtest_results).toBe(true);
	});

	it('preserves recovery metadata from the backend payload', () => {
		const row = parseManagerRow({
			id: 'S50001',
			name: 'BTC-RSI-S50001',
			symbol: 'BTC',
			timeframe: '1h',
			stage: 'gauntlet',
			has_backtest_results: false,
			recovery_active: true,
			recovery_status: 'repair_pending',
			recovery_attempt_count: 2,
			recovery_last_error: 'backtest worker crashed',
			recovery_cooldown_until: '2026-04-08T12:00:00Z',
			created_at: '2026-04-08T00:00:00Z'
		});

		expect(row.recovery_active).toBe(true);
		expect(row.recovery_status).toBe('repair_pending');
		expect(row.recovery_attempt_count).toBe(2);
		expect(row.recovery_last_error).toBe('backtest worker crashed');
		expect(row.recovery_cooldown_until).toBe('2026-04-08T12:00:00Z');
	});

	it('preserves parent hypothesis linkage from the backend payload', () => {
		const row = parseManagerRow({
			id: 'S70001',
			name: 'BTC-FUNDING-FADE-S70001',
			symbol: 'BTC-PERP',
			timeframe: '15m',
			stage: 'quick_screen',
			hypothesis_id: 'HYP-001',
			hypothesis_display_id: 'H00001',
			created_at: '2026-04-14T00:00:00Z'
		});

		expect(row.hypothesis_id).toBe('HYP-001');
		expect(row.hypothesis_display_id).toBe('H00001');
	});
});

describe('tradesPerMonth', () => {
	it('divides backtest trades by the full test window', () => {
		expect(tradesPerMonth({ total_trades: 120, backtest_months: 24 })).toBe(5);
	});

	it('is null when the count or window is missing or empty', () => {
		expect(tradesPerMonth({ total_trades: null, backtest_months: 12 })).toBeNull();
		expect(tradesPerMonth({ total_trades: 30, backtest_months: null })).toBeNull();
		expect(tradesPerMonth({ total_trades: 30, backtest_months: 0 })).toBeNull();
	});

	it('reads the combined window parsed from the list payload', () => {
		const row = parseManagerRow({
			id: 'S01001',
			name: 'BTC-TREND-S01001',
			stage: 'gauntlet',
			metrics: { total_trades: 90, backtest_months: 18 }
		});
		expect(tradesPerMonth(row)).toBe(5);
	});
});

describe('comparable backtest windows', () => {
	it('uses the complete split instead of labeling the results with the held-out dates', () => {
		const row = parseManagerRow({ metrics: {
			total_return_pct: 0.21, win_rate: 0.4, backtest_months: 24, total_trades: 48,
			start_date: '2025-10-01', end_date: '2026-01-01', annualized_return_reliable: false,
			in_sample: { start_date: '2024-01-01T00:00:00Z', end_date: '2025-09-30', backtest_months: 21, total_return_pct: 0.1, total_trades: 44 },
			out_of_sample: { start_date: '2025-10-01', end_date: '2026-01-01', backtest_months: 3, total_return_pct: 0.1, total_trades: 4 },
		} });
		expect(row.backtest_start).toBe('2024-01-01');
		expect(row.backtest_end).toBe('2026-01-01');
		expect(row.annualized_return).toBeCloseTo(10);
		expect(tradesPerMonth(row)).toBe(2);
	});

	it('does not borrow duration or rates from a different result or annualize less than three months', () => {
		for (const months of [undefined, 0, -1, 0.5, 2.9]) {
			const row = parseManagerRow({ metrics: { total_return_pct: 0.2, total_trades: 4, annualized_return_pct: 999, backtest_months: months },
				latest_metrics: { total_return_pct: 0.04, total_trades: 15, backtest_months: 14 } });
			expect(row.annualized_return).toBeNull();
			expect(row.cagr_is_reliable).toBe(false);
			if (!months || months < 1) expect(tradesPerMonth(row)).toBeNull();
		}
	});

	it('normalizes return ratios above 100%, zero trades and losses with the same units', () => {
		const large = parseManagerRow({ metrics: { total_return_pct: 1.25, total_trades: 0, backtest_months: 24 } });
		expect(large.total_return).toBe(125);
		expect(large.annualized_return).toBeCloseTo(50);
		expect(tradesPerMonth(large)).toBe(0);
		const loss = parseManagerRow({ metrics: { total_return_pct: -0.19, backtest_months: 24, win_rate: 0.23 } });
		expect(loss.annualized_return).toBeCloseTo(-10);
		const dates = parseManagerRow({ metrics: { total_return_pct: 0.1, total_trades: 10, start_date: '2024-01-01', end_date: '2025-01-01' } });
		expect(dates.backtest_months).toBeCloseTo(366 / 30.4375);
		expect(dates.annualized_return).toBeCloseTo(9.98, 2);
	});
});

describe('whole-window confirmations', () => {
	const last = {
		start_date: '2025-09-05T00:00:00+00:00', end_date: '2026-06-30T20:00:00+00:00',
		backtest_months: 9.8179, total_trades: 55, total_return_pct: 0.09494, annualized_return_reliable: true
	};
	const empty = { total_trades: 0, total_return_pct: 0, start_date: null, end_date: null, backtest_months: null };
	const warmup = { ...empty, start_date: '2025-08-01', end_date: '2025-09-04', backtest_months: 1.1 };

	it('uses the scored dates for the empty placeholder and older warmup format', () => {
		for (const first of [empty, warmup]) {
			const row = parseManagerRow({ metrics: {
				...last, scored_window: 'whole', in_sample: first, out_of_sample: last,
				backtest_months: null, annualized_return_reliable: false
			} });
			expect(row.backtest_start).toBe('2025-09-05');
			expect(row.backtest_end).toBe('2026-06-30');
			expect(row.backtest_months).toBe(9.8179);
			expect(tradesPerMonth(row)).toBeCloseTo(5.602);
			expect(row.annualized_return).toBeCloseTo((1.09494 ** (12 / 9.8179) - 1) * 100);
		}
	});

	it('keeps a dated zero-trade split and withholds rates for missing split history', () => {
		for (const scored_window of ['split', undefined]) {
			const base = { ...last, scored_window, out_of_sample: last };
			const row = parseManagerRow({ metrics: { ...base, in_sample: warmup } });
			expect(row.backtest_months).toBeCloseTo(10.9179);
			const unknown = parseManagerRow({ metrics: { ...base, in_sample: empty } });
			expect(unknown.backtest_months).toBeNull();
			expect(unknown.annualized_return).toBeNull();
		}
	});
});
