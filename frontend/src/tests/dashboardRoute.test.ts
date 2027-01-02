import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get, writable, type Writable } from 'svelte/store';
import { EXAMPLE_KEY, DRAFT_KEY, LAST_DRAFT_KEY } from '$lib/utils/manualSession';
import { mount, tick, unmount } from 'svelte';

import DashboardPage from '../routes/+page.svelte';
import { load } from '../routes/+page';
import type { ForvenDashboardResponse, ForvenRiskStatus, ForvenTrade } from '$lib/api';
import type { LiveFleet, LiveFleetStrategy } from '$lib/api/dashboard';
import { pilot, type PilotState } from '$lib/stores/pilot';
import { snapshot } from './pilotFixture';
import { resetFleet } from '$lib/stores/exposure';
import { forvenDashboard, forvenOpenTrades, forvenRisk, shellHealth } from '$lib/stores/forven';

const pilotFixture = pilot as unknown as Writable<PilotState>;
const apiMocks = vi.hoisted(() => ({
	getAgentProviderHealth: vi.fn(),
	getForvenDashboard: vi.fn(),
	getForvenRisk: vi.fn(),
	getForvenOpenTrades: vi.fn(),
	getForvenEquityHistory: vi.fn(),
}));

const dashboardApiMocks = vi.hoisted(() => ({
	getLiveFleet: vi.fn(),
	getWalletPnl: vi.fn(),
	getSchedulerJobs: vi.fn(),
	getPaperSummary: vi.fn(),
	getDashboardFunnel: vi.fn(),
	getTaskHealth: vi.fn(),
}));

const realtimeController = vi.hoisted(() => ({ start: vi.fn(), stop: vi.fn(), trigger: vi.fn() }));

vi.mock('$lib/stores/pilot', async () => ({
	pilot: (await import('svelte/store')).writable<PilotState>({ mode: 'slots', view: null, reason: null }),
}));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/api', () => apiMocks);
vi.mock('$lib/api/dashboard', () => dashboardApiMocks);
vi.mock('$lib/stores/forvenWebSocket', () => ({
	forvenLivePrices: writable({ SOL: 120, BTC: 84000 }), forvenWsConnected: writable(true),
}));
vi.mock('$lib/utils/realtime', () => ({
	createRealtimeRefresh: vi.fn((refresh: () => Promise<void>, options: { seeded?: boolean }) =>
		options.seeded ? realtimeController : {
			start: () => { void refresh(); }, stop: vi.fn(), trigger: vi.fn(),
		}),
}));
vi.mock('$lib/components/dashboard/CriticalAlertsBanner.svelte', async () => ({
	default: (await import('./fixtures/Stub.svelte')).default,
}));
vi.mock('$lib/components/dashboard/LivePnlPanel.svelte', async () => ({
	default: (await import('./fixtures/Stub.svelte')).default,
}));

function liveStrategy(overrides: Partial<LiveFleetStrategy>): LiveFleetStrategy {
	return {
		strategy_id: 'S1',
		name: 'SOL-IV_BAND_BREAK-S1',
		display_name: null,
		symbol: 'SOL/USDT',
		timeframe: '1h',
		live_since: '2026-07-21T14:40:57+00:00',
		state: 'watching',
		open_trade_ids: [],
		trades: { closed: 2, wins: 1, losses: 1, failed: 0, win_rate: 0.5, net_pnl_usd: 23.27, last_trade_at: '2026-09-25T11:02:07+00:00' },
		last_scan: { at: new Date().toISOString(), signal_type: 'evaluate', matched: false, executed: false, reason: 'no_signal' },
		blocked_entries: { window_days: 30, count: 0, last_at: null, last_reason: null, top_reason: null, top_count: 0 },
		...overrides,
	};
}

function buildFleet(strategies: LiveFleetStrategy[]): LiveFleet {
	return {
		generated_at: new Date().toISOString(),
		stale_after_seconds: 900,
		strategies,
		live_bots_armed: 0,
		realized: {
			'7d': { closed: 4, wins: 3, losses: 1, net_pnl_usd: 24.58, win_rate: 0.75, profit_factor: 39.2 },
			'30d': { closed: 12, wins: 5, losses: 7, net_pnl_usd: 24.39, win_rate: 0.42, profit_factor: 4.99 },
			all: { closed: 66, wins: 13, losses: 52, net_pnl_usd: 15.39, win_rate: 0.2, profit_factor: 1.56 },
		},
		recent_fills: [],
		capacity: {
			margin_cap_pct: 80,
			cohort_size: strategies.length,
			slice_usd: 170,
			capacity_scale: 1,
			wallets: [{ wallet: 'long', sides: ['long'], equity_usd: 535, capacity_usd: 428, worst_case_margin_usd: 373, over_capacity: false }],
			conflicts: strategies.length > 1 ? [{ coin: 'BTC', sides: ['long', 'short'], strategy_ids: ['S1', 'S2'] }] : [],
		},
	};
}

const LIVE_FLEET = buildFleet([
	liveStrategy({ strategy_id: 'S1', state: 'in_position', open_trade_ids: ['E1'] }),
	liveStrategy({
		strategy_id: 'S2',
		symbol: 'BTC/USDT',
		state: 'blocked',
		blocked_entries: {
			window_days: 30,
			count: 84,
			last_at: new Date().toISOString(),
			last_reason: 'BLOCKED BTC live — validated leverage 1.3 cannot be applied exactly at the exchange',
			top_reason: null,
			top_count: 84,
		},
	}),
]);

const DASHBOARD: ForvenDashboardResponse = {
	execution_mode: 'paper',
	live_strategy_count: 2,
	live_bot_count: 0,
	trading_allowed: true,
	daemon_running: true,
	last_scan: new Date().toISOString(),
	account: { accountValue: 1018.73, withdrawable: 1018.73, totalMarginUsed: 134.18, network: 'mainnet', source: 'books_only' },
	daily_risk: { start_equity: 1018.97, current_equity: 1018.73 },
	risk: { high_water_mark: 1032.39, drawdown_pct: 0.0132 },
	circuit_breakers: { hl_price: 'closed', hl_trade: 'closed', hl_account: 'closed' },
	prices: { SOL: 119.5 },
};

const RISK: ForvenRiskStatus = {
	kill_switch_enabled: false,
	kill_switch_active: false,
	daily_loss_halt: false,
	high_water_mark: 1032.39,
	limits: { max_drawdown: 0.3, daily_loss_limit: 0.05 },
	portfolio_budget_live: {
		total_open_risk_usd: 5.69,
		total_open_risk_limit_usd: 50.9,
		total_open_risk_used_frac: 0.11,
		stops_missing: 0,
		positions: [{ trade_id: 'E1', asset: 'SOL', direction: 'long', stop_price: 116.94, risk_usd: 5.69, notional_usd: 268.81, book: 'long' }],
		per_book: { long: { gross_notional_usd: 268.81, margin_usd: 134.4, equity_usd: 528.63, limit_usd: 422.9, positions: 1 } },
		strategy_sizing: [{ strategy_id: 'S1', mode: 'system', effective_usd: 169.68, binding: 'slice' }],
	},
};

const OPEN_TRADES: ForvenTrade[] = [
	{ id: 'E1', asset: 'SOL', direction: 'long', strategy_id: 'S1', execution_type: 'live', entry_price: 119.47, fill_entry_price: 119.47, size: 2.25, leverage: 2, opened_at: '2026-09-25T11:02:07+00:00' },
	{ id: 'P1', asset: 'BTC', direction: 'long', strategy_id: 'S9', execution_type: 'paper', entry_price: 80688.7, size: 0.1, opened_at: '2026-09-18T11:00:00+00:00' },
];

async function flush(): Promise<void> {
	for (let i = 0; i < 4; i += 1) {
		await Promise.resolve();
		await tick();
	}
}

function text(target: HTMLElement, testId: string): string {
	return target.querySelector(`[data-testid="${testId}"]`)?.textContent?.replace(/\s+/g, ' ') ?? '';
}

describe('live-first dashboard', () => {
	let app: ReturnType<typeof mount> | null = null;
	let target: HTMLDivElement;

	function mockBackend(dashboard: ForvenDashboardResponse, fleet: LiveFleet | Error, trades = OPEN_TRADES) {
		apiMocks.getForvenDashboard.mockResolvedValue(dashboard);
		apiMocks.getForvenRisk.mockResolvedValue(RISK);
		apiMocks.getForvenOpenTrades.mockResolvedValue(trades);
		apiMocks.getForvenEquityHistory.mockResolvedValue({ base: 1000, curve: [] });
		if (fleet instanceof Error) dashboardApiMocks.getLiveFleet.mockRejectedValue(fleet);
		else dashboardApiMocks.getLiveFleet.mockResolvedValue(fleet);
		dashboardApiMocks.getSchedulerJobs.mockResolvedValue([]);
		dashboardApiMocks.getPaperSummary.mockResolvedValue({
			sessions: [],
			totals: { session_count: 16, closed_count: 69, open_count: 5, realized_pnl_usd: -6276.74, win_rate_pct: 20.3, close_reasons: {} },
			include_deployed: false,
			timestamp: '',
		});
		dashboardApiMocks.getDashboardFunnel.mockResolvedValue([
			{ state: 'generated', count: 3 },
			{ state: 'paper', count: 16 },
			{ state: 'deployed', count: 6 },
		]);
		dashboardApiMocks.getTaskHealth.mockResolvedValue({ status: 'ok', issues: [] });
	}

	async function render(fleet: LiveFleet | null) {
		app = mount(DashboardPage, { target, props: { data: { fleet } } });
		await flush();
	}

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
		resetFleet();
		shellHealth.set('ready');
		pilotFixture.set({ mode: 'slots', view: null, reason: null });
		forvenDashboard.set(null);
		forvenRisk.set(null);
		forvenOpenTrades.set([]);
	});

	afterEach(() => {
		if (app) unmount(app);
		sessionStorage.clear();
		app = null;
		target.remove();
		vi.clearAllMocks();
	});

	it('shows real-money positions only, the live strategy scorecard, and why entries were blocked', async () => {
		mockBackend(DASHBOARD, LIVE_FLEET);
		await render(LIVE_FLEET);

		expect(text(target, 'live-mode')).toContain('Live · mainnet · 2 strategies');
		expect(text(target, 'live-status-bar')).toContain('Kill switch disarmed');

		const positions = text(target, 'live-positions');
		expect(positions).toContain('Live positions (1)');
		expect(positions).toContain('S1');
		expect(positions).toContain('long');
		expect(positions).not.toContain('S9');

		const scorecard = text(target, 'live-strategies');
		expect(scorecard).toContain('In position');
		expect(scorecard).toContain('Blocked');
		expect(scorecard).toContain('validated leverage 1.3 cannot be applied');
		expect(scorecard).toContain('$169.68');

		expect(text(target, 'attention-panel')).toContain('S2 entries blocked (84× in 30d)');
		expect(text(target, 'attention-panel')).toContain('S1, S2 all trade BTC long/short live');
		expect(text(target, 'wallet-capacity')).toContain('worst case $373.00 of $422.90');
		expect(text(target, 'realized-tile')).toContain('+$24.39');
		expect(text(target, 'ops-footer')).toContain('16 strategies · 5 open');
		expect(text(target, 'ops-footer')).toContain('live 6');
		expect(realtimeController.start).toHaveBeenCalledTimes(1);
	});

	it.each([
		['stale', { synced_at: new Date(Date.now() - 360_000).toISOString() }, 'Wallet data is stale'],
		['estimated', { source: 'estimated', degraded: true }, 'Wallet balance could not be verified'],
		['missing time', { synced_at: null }, 'Wallet balance could not be verified'],
	] as const)('identifies %s wallet readings and hides unverified amounts', async (_, fields, warning) => {
		mockBackend({ ...DASHBOARD, account: { ...DASHBOARD.account, ...fields } }, LIVE_FLEET);
		await render(LIVE_FLEET);
		const account = text(target, 'account-tiles');
		expect(account).toContain(warning);
		expect(account).toContain('Unavailable');
		expect(account).not.toContain('1,018.73');
		expect(account).not.toContain('528.63');
		expect(target.querySelector('[data-testid="account-tiles"] a')?.getAttribute('href')).toBe('/live-trades');
	});

	it('uses the shared pool budget, current wallet balance and selected measured subtotal', async () => {
		const fleet = buildFleet([]);
		fleet.realized['30d'] = { closed: 146, measured_count: 33, incomplete_count: 113, measurement_status: 'partial',
			measured_net_pnl_usd: -10.203945, net_pnl_usd: null, wins: 4, losses: 29, win_rate: 4/33, profit_factor: 0.153 };
		mockBackend({ ...DASHBOARD, account: { ...DASHBOARD.account, accountValue: 1014.29, synced_at: new Date().toISOString() },
			daily_risk: {start_equity: 1007.31, current_equity: 1000} }, fleet);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: {
			allocator: 'pool', total_open_risk_usd: 10.86, total_open_risk_limit_usd: 75,
			shared_pool: { active: true, normal_risk_used_usd: 22.48, total_risk_limit_usd: 50.73 },
		} });
		await render(fleet);
		const account = text(target, 'account-tiles');
		expect(account).toContain('+$6.98');
		expect(account).toContain('Normal risk $22.48');
		expect(account).toContain('44.3% of $50.73 budget');
		expect(account).not.toContain('$10.86');
		expect(text(target, 'realized-tile')).toContain('Measured net only · 30d');
		expect(text(target, 'realized-tile')).toContain('−$10.20');
		expect(text(target, 'realized-tile')).toContain('33 of 146 closes measured');
	});

	it.each(['current', 'other'])('shows only matching wallet totals for the %s wallet', async (scope) => {
		const now = Date.now();
		mockBackend({ ...DASHBOARD, account: { ...DASHBOARD.account, source: 'exchange', account_scope: 'current',
			synced_at: new Date(now).toISOString() } }, LIVE_FLEET);
		dashboardApiMocks.getWalletPnl.mockResolvedValueOnce({ account_scope: scope, as_of: now,
			windows: { '30d': { gross: 11, fees: 1.5, funding: -0.1, net: 9.4, fills: 88,
				curve: [{time: now - 86400000, value: 0}, {time: now, value: 9.4}] } } });
		await render(LIVE_FLEET);
		await flush();
		const tile = text(target, 'realized-tile');
		if (scope === 'current') {
			expect(tile).toContain('Wallet net · 30d UTC');
			expect(tile).toContain('+$9.40');
			expect(tile).toContain('88 fills');
		} else {
			expect(tile).toContain('+$24.39');
			expect(tile).not.toContain('Wallet net');
		}
	});

	it('distinguishes wallet sync time from the last page refresh', async () => {
		const account = { ...DASHBOARD.account, synced_at: new Date(Date.now() - 120_000).toISOString() };
		mockBackend({ ...DASHBOARD, account }, LIVE_FLEET);
		await render(LIVE_FLEET);
		expect(text(target, 'account-tiles')).toContain('Wallet synced 2m ago');
		expect(text(target, 'account-tiles')).toContain('528.63');
	});

	it('combines market and state filters without changing alerts or totals', async () => {
		mockBackend(DASHBOARD, LIVE_FLEET);
		await render(LIVE_FLEET);
		const table = target.querySelector('[data-testid="live-strategies"]')!;
		const search = table.querySelector('input')!;
		const state = table.querySelector('select')!;
		search.value = 'btc';
		search.dispatchEvent(new Event('input'));
		await tick();
		expect(table.textContent).toContain('1 of 2');
		expect(table.textContent).not.toContain('SOL/USDT');
		state.value = 'watching';
		state.dispatchEvent(new Event('change'));
		await tick();
		expect(table.textContent).toContain('No live strategies match');
		expect(text(target, 'attention-panel')).toContain('S2 entries blocked');
		table.querySelector('button')!.click();
		await tick();
		expect(table.textContent).toContain('SOL/USDT');
		expect(table.textContent).toContain('BTC/USDT');
	});

	it('retains a recovery hold from the available Risk response during a partial refresh', async () => {
		mockBackend(DASHBOARD, LIVE_FLEET);
		apiMocks.getForvenDashboard.mockRejectedValueOnce(new Error('Account temporarily unavailable'));
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, recovery_requires_operator: true, recovery_summary: 'Unverified synthetic close' });
		await render(LIVE_FLEET);
		expect(target.textContent).toContain('Unavailable: account');
		expect(text(target, 'attention-panel')).toContain('Exchange recovery needs you');
		expect(text(target, 'attention-panel')).toContain('Unverified synthetic close');
		expect(text(target, 'live-status-bar')).toContain('Recovery needs you');
	});

	it('keeps urgent notices visible without showing a false wallet failure during a slow paper startup', async () => {
		const empty = buildFleet([]);
		const dashboard = { ...DASHBOARD, live_strategy_count: 0 };
		mockBackend(dashboard, empty, []);
		let resolve!: (value: ForvenDashboardResponse) => void;
		apiMocks.getForvenDashboard.mockReturnValueOnce(new Promise(r => { resolve = r; }));
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, kill_switch_active: true, portfolio_budget_live: { positions: [] } });
		apiMocks.getAgentProviderHealth.mockResolvedValueOnce({ warnings: [{ agent_id: 'sample', provider: 'sample' }] });
		await render(empty);
		expect(target.textContent).toContain('Checking account and open positions');
		expect(text(target, 'attention-panel')).toContain('Kill switch tripped');
		expect(target.textContent).not.toContain('Wallet balance could not be verified');
		expect(target.textContent).not.toContain('Connect provider');
		resolve(dashboard);
		await flush();
		expect(text(target, 'no-live')).toContain('Review your paper strategies');
		expect(target.textContent).not.toContain('Wallet balance could not be verified');
		expect(target.textContent).toContain('Connect provider');
		expect(target.textContent!.indexOf('Connect provider')).toBeGreaterThan(target.textContent!.indexOf('Review your paper strategies'));
	});

	it('falls back to a paper-only state when nothing trades real money', async () => {
		const paperOnly = buildFleet([]);
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, paperOnly, [OPEN_TRADES[1]]);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		await render(paperOnly);

		expect(text(target, 'live-mode')).toContain('Paper only');
		expect(target.querySelector('[data-testid="no-live"]')).toBeTruthy();
		expect(target.querySelector('[data-testid="live-positions"]')).toBeNull();
	});

	it('returns to the most recent offline draft without changing its research permissions', async () => {
		sessionStorage.setItem(DRAFT_KEY, '{"selectedKey":"old"}');
		sessionStorage.setItem(EXAMPLE_KEY, JSON.stringify({
			selectedKey: 'adl', source: 'builtin', symbol: 'BTC/USDT', timeframe: '1h',
			startDate: '2026-01-01', endDate: '2026-04-01', paramsDraft: {},
			profileDraft: {
				sizingMode: 'full', riskPct: null, fixedSize: null, atrMultiplier: null,
				stopLossPct: null, takeProfitPct: null, trailingStopPct: null, timeStopBars: null,
			},
			initialCapital: null, feeBps: null, slippageBps: null, leverage: null,
			tradeMode: '', overrideProfile: false, showExecution: false,
		}));
		sessionStorage.setItem(LAST_DRAFT_KEY, EXAMPLE_KEY);
		const empty = buildFleet([]);
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, empty, []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		await render(empty);
		const resume = target.querySelector('a[href^="/backtest/new"]');
		expect(resume?.getAttribute('href')).toBe('/backtest/new?example=1&resume=1');
		expect(resume?.textContent).toContain('Resume');
	});

	it('keeps the signed shared-account status distinct from an empty strategy fleet', async () => {
		const fleet = buildFleet([]);
		mockBackend({ ...DASHBOARD, account: { network: 'testnet' }, live_strategy_count: 0 }, fleet, []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		pilotFixture.set({ mode: 'pool', view: snapshot(Date.now()).current, reason: null });
		await render(fleet);
		expect(text(target, 'live-status-bar')).toContain('Testnet · Running · 2 open strategy positions');
		expect(text(target, 'live-status-bar')).not.toContain('Paper only');
		expect(text(target, 'pilot-monitor')).toContain('Strategy positions2');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
		pilotFixture.set({ mode: 'pool', view: null, reason: 'display_expired' });
		await tick();
		expect(text(target, 'pilot-monitor')).toContain('Status unknown');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
	});

	it('retains the reported bot and distinguishes activity from configured mode', async () => {
		const fleet = { ...buildFleet([]), live_bots_armed: 1 };
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, fleet, []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		await render(fleet);
		expect(text(target, 'live-mode')).toContain('mainnet · 1 bot · configured for paper');
		expect(text(target, 'live-status-bar')).toContain('Counts disagree · Review exposure');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
	});

	it('keeps live mode visible when the last position is closed', async () => {
		const fleet = buildFleet([]);
		mockBackend({ ...DASHBOARD, execution_mode: 'live', live_strategy_count: 0 }, fleet, []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, open_positions: 0, portfolio_budget_live: { positions: [] } });
		await render(fleet);
		expect(text(target, 'live-mode')).toContain('Live mode · mainnet · no open positions');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
		expect(target.querySelector('a[href="/live-trades"]')).toBeTruthy();
	});

	it('exposes live positions even after the last strategy has been disarmed', async () => {
		const empty = buildFleet([]);
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, empty);
		await render(empty);
		expect(text(target, 'live-mode')).toContain('Live · mainnet · 1 open position');
		expect(text(target, 'live-positions')).toContain('S1');
		expect(target.textContent).not.toContain('Paper only');
	});

	it('retains evidence of live positions if the open-trades response is unexpectedly empty', async () => {
		const empty = buildFleet([]);
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, empty, []);
		await render(empty);
		expect(text(target, 'live-mode')).toContain('Live · mainnet');
		expect(text(target, 'live-status-bar')).toContain('Counts disagree · Review exposure');
		expect(target.textContent).not.toContain('Paper only');
	});

	it('does not override a confirmed live count with an empty strategy snapshot', async () => {
		const empty = buildFleet([]);
		mockBackend(DASHBOARD, empty, []);
		await render(empty);
		expect(text(target, 'live-mode')).toContain('Live · mainnet · 2 strategies');
		expect(text(target, 'live-status-bar')).toContain('Counts disagree · Review exposure');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
	});

	it('keeps a missing positions request distinct from an empty book', async () => {
		const empty = buildFleet([]);
		mockBackend({ ...DASHBOARD, live_strategy_count: 0 }, empty, []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		apiMocks.getForvenOpenTrades.mockRejectedValueOnce(new Error('down'));
		await render(empty);
		expect(text(target, 'live-mode')).toContain('Live status unknown');
		expect(target.textContent).not.toContain('Paper only');
		expect(target.textContent).toContain('Retry');
	});

	it('shows the live status without waiting for slow history and schedules', async () => {
		mockBackend(DASHBOARD, LIVE_FLEET);
		apiMocks.getForvenEquityHistory.mockReturnValueOnce(new Promise(() => {}));
		dashboardApiMocks.getSchedulerJobs.mockReturnValueOnce(new Promise(() => {}));
		await render(LIVE_FLEET);
		expect(text(target, 'live-mode')).toContain('Live · mainnet');
		expect(text(target, 'live-positions')).toContain('S1');
		expect(target.textContent).toContain('Loading performance');
	});

	it('does not overwrite a newer heartbeat or publish after navigation', async () => {
		mockBackend(DASHBOARD, LIVE_FLEET);
		let resolve!: (value: ForvenDashboardResponse) => void;
		apiMocks.getForvenDashboard.mockReturnValueOnce(new Promise(r => { resolve = r; }));
		await render(LIVE_FLEET);
		const recent = { ...DASHBOARD, trading_allowed: false };
		forvenDashboard.set(recent);
		await unmount(app!);
		app = null;
		resolve(DASHBOARD);
		await flush();
		expect(get(forvenDashboard)).toBe(recent);
	});

	it('never claims paper-only when the live counts are unknown', async () => {
		const olderBackend: ForvenDashboardResponse = { ...DASHBOARD };
		delete olderBackend.live_strategy_count;
		mockBackend(olderBackend, new Error('404'), []);
		apiMocks.getForvenRisk.mockResolvedValueOnce({ ...RISK, portfolio_budget_live: { positions: [] } });
		await render(null);

		expect(text(target, 'live-mode')).toContain('Live status unknown');
		expect(target.querySelector('[data-testid="no-live"]')).toBeNull();
		expect(target.textContent).toContain('Live strategy data is unavailable right now');
	});
});

describe('dashboard loader', () => {
	it('redirects legacy ?view= tabs to /', async () => {
		for (const view of ['quant_factory', 'beta']) {
			const url = new URL(`http://localhost/?view=${view}`);
			await expect(load({ url } as never)).rejects.toMatchObject({ status: 301, location: '/' });
		}
	});

	it('returns the live fleet, or null when it cannot be loaded', async () => {
		dashboardApiMocks.getLiveFleet.mockResolvedValueOnce(LIVE_FLEET);
		const result = await load({ url: new URL('http://localhost/') } as never);
		expect(result && await result.fleet).toEqual(LIVE_FLEET);

		dashboardApiMocks.getLiveFleet.mockRejectedValueOnce(new Error('down'));
		const missing = await load({ url: new URL('http://localhost/') } as never);
		expect(missing && await missing.fleet).toBeNull();
	});

	it('allows navigation and onboarding before strategy data is available', async () => {
		dashboardApiMocks.getLiveFleet.mockReturnValueOnce(new Promise(() => {}));
		const result = await Promise.race([
			load({ url: new URL('http://localhost/') } as never),
			new Promise(resolve => setTimeout(() => resolve(null), 50)),
		]);
		expect(result).toEqual({ fleet: expect.any(Promise) });
	});
});
