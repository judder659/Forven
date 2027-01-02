import { describe, expect, it } from 'vitest';
import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
import type { LiveFleet, LiveFleetStrategy, SchedulerJobSummary } from '$lib/api/dashboard';
import {
	buildAttentionItems,
	cumulativePnlSeries,
	realizedChart,
	realizedSummary,
	failingJobs,
	formatAge,
	groupConflicts,
	dashboardMarks,
	isLiveTrade,
	liveActivity,
} from '$lib/utils/liveDashboard';

const NOW = Date.parse('2026-09-25T12:00:00Z');

function strategy(overrides: Partial<LiveFleetStrategy>): LiveFleetStrategy {
	return {
		strategy_id: 'S1',
		name: 'name',
		display_name: null,
		symbol: 'BTC/USDT',
		timeframe: '1h',
		live_since: null,
		state: 'watching',
		open_trade_ids: [],
		trades: { closed: 0, wins: 0, losses: 0, failed: 0, win_rate: null, net_pnl_usd: 0, last_trade_at: null },
		last_scan: { at: '2026-09-25T11:59:00+00:00', signal_type: 'evaluate', matched: false, executed: false, reason: 'no_signal' },
		blocked_entries: { window_days: 30, count: 0, last_at: null, last_reason: null, top_reason: null, top_count: 0 },
		...overrides,
	};
}

function fleet(strategies: LiveFleetStrategy[]): LiveFleet {
	const empty = { closed: 0, wins: 0, losses: 0, net_pnl_usd: 0, win_rate: null, profit_factor: null };
	return {
		generated_at: '2026-09-25T12:00:00Z',
		stale_after_seconds: 900,
		strategies,
		live_bots_armed: 0,
		realized: { '7d': empty, '30d': empty, all: empty },
		recent_fills: [],
		capacity: null,
	};
}

function job(overrides: Partial<SchedulerJobSummary>): SchedulerJobSummary {
	return {
		id: 'forven-job',
		name: 'Job',
		enabled: true,
		lastRunAt: null,
		nextRunAt: null,
		runningSince: null,
		lastStatus: 'ok',
		lastError: null,
		...overrides,
	};
}

describe('isLiveTrade', () => {
	it('keeps only real-money rows', () => {
		expect(isLiveTrade({ execution_type: 'live' })).toBe(true);
		expect(isLiveTrade({ execution_type: 'LIVE' })).toBe(true);
		expect(isLiveTrade({ execution_type: 'paper' })).toBe(false);
		expect(isLiveTrade({ source: 'exchange' })).toBe(true);
		expect(isLiveTrade({ source: 'exchange', execution_type: 'paper' })).toBe(false);
		expect(isLiveTrade({ source: 'exchange', execution_type: 'replay' })).toBe(false);
		expect(isLiveTrade({})).toBe(false);
	});
});

describe('dashboard quotes', () => {
	it('respects a socket clear and ages out fallback quotes', () => {
		const account = { prices: { BTC: 100 }, prices_as_of: NOW / 1000 };
		expect(dashboardMarks(account, {}, true, NOW)).toEqual({});
		expect(dashboardMarks(account, { ETH: 2 }, true, NOW)).toEqual({ ETH: 2 });
		expect(dashboardMarks(account, {}, false, NOW + 119000)).toEqual({ BTC: 100 });
		expect(dashboardMarks(account, {}, false, NOW + 121000)).toEqual({});
		expect(dashboardMarks(account, {}, false, NOW - 1000)).toEqual({});
		expect(dashboardMarks({ prices: account.prices }, {}, false, NOW)).toEqual({});
	});
});

describe('live exposure', () => {
	const none = { live_strategy_count: 0, live_bot_count: 0, execution_mode: 'paper' };
	it('requires verified account, risk and position reads to say paper', () => {
		expect(liveActivity(none, {}, []).paperOnly).toBe(true);
		expect(liveActivity({ ...none, execution_mode: undefined }, {}, []).paperOnly).toBe(false);
		expect(liveActivity({ ...none, execution_mode: 'live' }, {}, []).paperOnly).toBe(false);
		expect(liveActivity(none, null, []).paperOnly).toBe(false);
		expect(liveActivity(none, {}, null).paperOnly).toBe(false);
		expect(liveActivity(none, {}, [{}]).paperOnly).toBe(false);
		expect(liveActivity(none, { recovery_active: true }, []).paperOnly).toBe(false);
		expect(liveActivity(none, {}, [], null).paperOnly).toBe(false);
		expect(liveActivity({ ...none, live_bot_count: -1 }, {}, []).paperOnly).toBe(false);
	});
	it('keeps positive risk and bot readings visible through missing strategy data', () => {
		expect(liveActivity(null, { open_positions: 3 }, []).positionCount).toBe(3);
		expect(liveActivity({ ...none, live_bot_count: 1 }, null, null)).toMatchObject({
			live: true, botCount: 1, paperOnly: false,
		});
	});
});

describe('failingJobs', () => {
	it('treats an ok run that reports a message as healthy', () => {
		const jobs = [
			job({ id: 'a', lastStatus: 'error', lastError: 'Job execution timed out' }),
			job({ id: 'b', lastStatus: ' OK ', lastError: '0 eligible of 16 scanned' }),
			job({ id: 'c', lastStatus: 'failed', enabled: false }),
			job({ id: 'd', lastStatus: '' }),
			job({ id: 'e', lastStatus: ' FAILED ' }),
			job({ id: 'f', lastStatus: 'timeout' }),
		];
		expect(failingJobs(jobs).map((entry) => entry.id)).toEqual(['a', 'e', 'f']);
	});
});

describe('buildAttentionItems', () => {
	it('orders critical before warning before info and explains blocked strategies', () => {
		const items = buildAttentionItems({
			dashboard: { trading_allowed: false, trading_reason: 'Daily loss limit', daemon_running: true } as ForvenDashboardResponse,
			risk: { portfolio_budget_live: { stops_missing: 1 } } as ForvenRiskStatus,
			fleet: fleet([
				strategy({
					strategy_id: 'S2',
					state: 'blocked',
					blocked_entries: {
						window_days: 30,
						count: 84,
						last_at: '2026-09-24T09:55:45+00:00',
						last_reason: 'Failed-open cooldown. Wait 0.4m before retrying.',
						in_force_reason: 'validated leverage 1.3 cannot be applied exactly at the exchange',
						top_reason: null,
						top_count: 84,
					},
				}),
			]),
			schedulerJobs: [job({ id: 'forven-scanner-hourly', name: 'Live Scanner Execution Worker', lastStatus: 'error', lastError: 'timed out' })],
			pendingApprovals: 2,
			now: NOW,
		});

		expect(items.map((item) => item.severity)).toEqual(['critical', 'critical', 'warning', 'warning', 'info']);
		const blocked = items.find((item) => item.id === 'blocked-S2');
		expect(blocked?.title).toBe('S2 entries blocked (84× in 30d)');
		expect(blocked?.detail).toContain('leverage 1.3');
		expect(blocked?.href).toBe('/lab/strategy/S2');
		expect(items.find((item) => item.id === 'stops-missing')?.title).toBe('1 live position without a stop');
		expect(items.at(-1)?.title).toBe('2 approvals waiting');
	});

	it('ranks trading-job failures above research and data job failures', () => {
		const items = buildAttentionItems({
			dashboard: null,
			risk: null,
			fleet: null,
			schedulerJobs: [
				job({ id: 'forven-data-funding-collect', name: 'Funding Collect', lastStatus: 'error' }),
				job({ id: 'forven-scanner-hourly', name: 'Live Scanner Execution Worker', lastStatus: 'error' }),
				job({ id: 'forven-strategy-creation', name: 'Strategy Creation', lastStatus: 'error' }),
			],
			pendingApprovals: 0,
			now: NOW,
		});
		expect(items.map((item) => [item.id, item.severity])).toEqual([
			['job-forven-scanner-hourly', 'warning'],
			['job-forven-data-funding-collect', 'info'],
			['job-forven-strategy-creation', 'info'],
		]);
	});

	it('escalates an unscanned strategy that is holding a position', () => {
		const items = buildAttentionItems({
			dashboard: null,
			risk: null,
			fleet: fleet([
				strategy({ strategy_id: 'S1', state: 'stale', open_trade_ids: ['E1'], last_scan: null }),
				strategy({ strategy_id: 'S3', state: 'stale' }),
			]),
			schedulerJobs: [],
			pendingApprovals: 0,
			now: NOW,
		});

		expect(items).toHaveLength(2);
		expect(items[0]).toMatchObject({ id: 'stale-S1', severity: 'critical', detail: 'No scans since it went live.' });
		expect(items[0].title).toContain('while holding a position');
		expect(items[1]).toMatchObject({ id: 'stale-S3', severity: 'warning', detail: 'Last scan 60s ago.' });
	});

	it('is empty when everything is fine', () => {
		const items = buildAttentionItems({
			dashboard: { trading_allowed: true, daemon_running: true, circuit_breakers: { hl_trade: 'closed' } } as ForvenDashboardResponse,
			risk: { kill_switch_active: false, daily_loss_halt: false } as ForvenRiskStatus,
			fleet: fleet([strategy({ state: 'in_position', open_trade_ids: ['E1'] })]),
			schedulerJobs: [job({})],
			pendingApprovals: 0,
			now: NOW,
		});
		expect(items).toEqual([]);
	});
});

describe('capacity and coin conflicts', () => {
	const capacity = {
		margin_cap_pct: 80,
		cohort_size: 6,
		slice_usd: 170,
		capacity_scale: 0.67,
		wallets: [
			{ wallet: 'long', sides: ['long'], equity_usd: 535, capacity_usd: 428, worst_case_margin_usd: 641, over_capacity: true },
			{ wallet: 'short', sides: ['short'], equity_usd: 488, capacity_usd: 390, worst_case_margin_usd: 300, over_capacity: false },
		],
		conflicts: [
			{ coin: 'BTC', sides: ['long', 'short'], strategy_ids: ['S01566', 'S05665'] },
			{ coin: 'BTC', sides: ['long', 'short'], strategy_ids: ['S05665', 'S06151'] },
			{ coin: 'ETH', sides: ['short'], strategy_ids: ['S03402', 'S06325'] },
		],
	};

	it('groups pairwise conflicts by coin', () => {
		expect(groupConflicts(capacity.conflicts)).toEqual([
			{ coin: 'BTC', sides: ['long', 'short'], strategyIds: ['S01566', 'S05665', 'S06151'] },
			{ coin: 'ETH', sides: ['short'], strategyIds: ['S03402', 'S06325'] },
		]);
	});

	it('flags each conflicting coin and each over-capacity wallet', () => {
		const items = buildAttentionItems({
			dashboard: null,
			risk: null,
			fleet: { ...fleet([]), capacity },
			schedulerJobs: [],
			pendingApprovals: 0,
			now: NOW,
		});
		expect(items.map((item) => item.id)).toEqual(['conflict-BTC', 'conflict-ETH', 'capacity-long']);
		expect(items[0].title).toBe('S01566, S05665, S06151 all trade BTC long/short live');
		expect(items[2].title).toBe('Live sizes scaled to 67% to fit the long wallet');
		expect(items[2].detail).toContain('worst case is $641.00 of margin against a $428.00 limit');
	});
});

describe('cumulativePnlSeries', () => {
	const curve = [
		{ time: '2026-09-01T00:00:00+00:00', value: 1010 },
		{ time: '2026-09-20T00:00:00+00:00', value: 1004 },
		{ time: '2026-09-23T00:00:00+00:00', value: 1030 },
		{ time: '2026-09-23T00:00:00.400+00:00', value: 1031 },
		{ time: '2026-09-25T12:00:00+00:00', value: 1031 },
	];

	it('starts a trailing window at zero from the P&L already banked before it', () => {
		// +10 was banked on 09-01, before the window: the window reads 4-10, 31-10.
		const series = cumulativePnlSeries(curve, 1000, 7 * 86_400_000, NOW);
		expect(series.map((point) => point.value)).toEqual([0, -6, 21, 21]);
		expect(series[0].timestamp).toBe('2026-09-18T12:00:00.000Z');
	});

	it('shows all history from zero and keeps one point per second', () => {
		const series = cumulativePnlSeries(curve, 1000, null, NOW);
		expect(series.map((point) => point.value)).toEqual([0, 10, 4, 31, 31]);
	});

	it('returns nothing without closed trades', () => {
		expect(cumulativePnlSeries([], 1000, null, NOW)).toEqual([]);
	});
});

describe('dashboard realized windows', () => {
	const history = {
		base: 1000, measurement_status: 'partial' as const, measured_count: 3, incomplete_count: 2,
		curve: [
			{time: '2026-07-01T00:00:00Z', value: 1010, pnl: 10},
			{time: '2026-09-18 12:00:00', value: 1004, pnl: -6},
			{time: '2026-09-18T12:00:00.400Z', value: 1005, pnl: 1},
			{time: '2026-09-25T12:00:00Z', value: 1005, pnl: 0, is_current: true},
		],
	};
	const book = fleet([]);
	book.generated_at = new Date(NOW).toISOString();
	book.realized['30d'] = { ...book.realized['30d'], closed: 4, measured_count: 2, incomplete_count: 2,
		measurement_status: 'partial', net_pnl_usd: null, measured_net_pnl_usd: -5.004 };
	book.realized['7d'] = { ...book.realized['7d'], closed: 2, measured_count: 2, measurement_status: 'complete', net_pnl_usd: -5 };

	it('uses the selected period and the fleet timestamp, before merging simultaneous closes', () => {
		expect(realizedSummary(book.realized['30d'])).toMatchObject({
			amount: -5.004, partial: true, coverage: '2 of 4 closes measured',
		});
		expect(realizedChart(history, book, '30d').at(-1)?.value).toBe(-5.004);
		expect(realizedSummary(book.realized['7d'])).toMatchObject({amount: -5, partial: false});
		const week = realizedChart(history, book, '7d');
		expect(week.map(point => point.value)).toEqual([-5, -5]);
		expect(week[0].timestamp).toBe('2026-09-18T12:00:00.400Z');
	});

	it('does not show an artificial zero or plot a mismatched snapshot', () => {
		expect(realizedSummary(book.realized.all).amount).toBeNull();
		expect(realizedSummary({ ...book.realized['30d'], measured_count: 0, incomplete_count: 4,
			measured_net_pnl_usd: null })).toMatchObject({amount: null, coverage: '0 of 4 closes measured'});
		expect(realizedSummary({ ...book.realized['30d'], measured_net_pnl_usd: 0 }).amount).toBe(0);
		expect(realizedChart(history, null, '7d')).toEqual([]);
		expect(realizedChart({...history, curve: history.curve.slice(0, 2)}, book, '7d')).toEqual([]);
		expect(realizedChart({...history, curve: history.curve.map((p, i) => i === 2 ? {...p, value: 1010} : p)}, book, '30d')).toEqual([]);
	});
});

describe('formatAge', () => {
	it('uses compact units', () => {
		expect(formatAge('2026-09-25T11:59:15Z', NOW)).toBe('45s');
		expect(formatAge('2026-09-25T11:48:00Z', NOW)).toBe('12m');
		expect(formatAge('2026-09-25T07:00:00Z', NOW)).toBe('5h');
		expect(formatAge('2026-09-22T12:00:00Z', NOW)).toBe('3d');
		expect(formatAge(null, NOW)).toBe('');
	});
});
