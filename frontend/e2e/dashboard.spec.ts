import { expect, test, type Page } from 'playwright/test';

test.beforeEach(async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', r => r.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await page.setViewportSize({ width: 1440, height: 980 });
});

test.afterEach(async ({ page }) => page.unrouteAll({ behavior: 'wait' }));

async function openDashboard(page: Page, live: boolean) {
	const errors: string[] = [];
	page.on('pageerror', error => errors.push(error.message));
	const now = Date.now();
	const stamp = new Date(now).toISOString();
	const scope = 'a'.repeat(64);
	const range = { closed: 3, wins: 2, losses: 1, net_pnl_usd: 23, win_rate: 2/3, profit_factor: 1.44 };
	const strategies = live ? ['Trend continuation', 'Range breakout'].map((name, i) => ({
		strategy_id: 'S' + (i + 1), name, symbol: i ? 'BTC/USDT' : 'SOL/USDT', timeframe: '1h',
		live_since: stamp, state: i ? 'watching' : 'in_position', open_trade_ids: i ? [] : ['E1'],
		trades: { ...range, failed: 0, last_trade_at: stamp }, blocked_entries: { count: 0, window_days: 30 },
		last_scan: { at: stamp, signal_type: 'evaluate', matched: false, executed: false, reason: 'no_signal' },
	})) : [];
	const trades = live ? [{
		id: 'E1', asset: 'SOL', direction: 'long', strategy_id: 'S1', execution_type: 'live',
		entry_price: 119.47, fill_entry_price: 119.47, size: 2.25, leverage: 2, opened_at: stamp,
	}] : [];
	const dashboard = {
		execution_mode: live ? 'live' : 'paper', live_strategy_count: strategies.length, live_bot_count: 0,
		system_mode: 'auto', daemon_running: true, trading_allowed: true, paused: false, last_scan: stamp,
		account: { network: live ? 'mainnet' : 'testnet', account_scope: scope, accountValue: 1014.29,
			withdrawable: 900, totalMarginUsed: 114.29, synced_at: stamp, source: live ? 'exchange' : 'paper' },
		risk: { kill_switch_active: false, daily_loss_halt: false, drawdown_pct: .018 },
		daily_risk: { start_equity: 1007.31 }, recovery: { active: false, requires_operator: false },
		circuit_breakers: { hl_price: 'closed', hl_trade: 'closed', hl_account: 'closed' },
	};
	const risk = {
		kill_switch_enabled: true, kill_switch_active: false, daily_loss_halt: false, system_paused: false,
		recovery_active: false, recovery_requires_operator: false, open_positions: trades.length,
		limits: { max_drawdown: .2, daily_loss_limit: .06 },
		portfolio_budget_live: live ? {
			total_open_risk_usd: 5, total_open_risk_limit_usd: 50, total_open_risk_used_frac: .1, stops_missing: 0,
			positions: [{ trade_id: 'E1', asset: 'SOL', direction: 'long', stop_price: 117.25, risk_usd: 5, notional_usd: 268, book: 'long' }],
			per_book: { long: { gross_notional_usd: 268, margin_usd: 134, equity_usd: 528, limit_usd: 422, positions: 1 } },
		} : undefined,
	};
	const values = [0, 1, -2, -1, -3, 1, 2, 2.5, 6, 5, 4, 8, 7, 9, 8, 9.4];
	const curve = values.map((value, i) => ({ value, time: now - (values.length - 1 - i) * 3600000 }));
	const wallet = { gross: 11, fees: 1.5, funding: -.1, net: 9.4, fills: 88, curve };
	const partial = { measurement_status: 'partial', measured_count: 1, incomplete_count: 2 };
	const fixtures: Record<string, unknown> = {
		'/api/system/heartbeat': { dashboard, risk, open_trades: trades, nav_indicators: {}, unavailable: [] },
		'/api/system/status': dashboard, '/api/dashboard': dashboard, '/api/risk': risk,
		'/api/forven/trades/open': trades,
		'/api/dashboard/live-fleet': {
			generated_at: stamp, stale_after_seconds: 900, live_bots_armed: 0, strategies,
			realized: live ? { '7d': range, '30d': range, all: range } : {},
			recent_fills: live ? [{ ...trades[0], id: 'F1', strategy_name: strategies[0].name,
				status: 'CLOSED', closed_at: stamp, net_pnl_usd: 12, close_reason: 'take_profit' }] : [],
		},
		'/api/forven/equity-history': { base: 1000, curve: [1005, 1003, 1023].map((value, i) => ({
			time: new Date(now - (3 - i) * 3600000).toISOString(), value,
		})) },
		'/api/dashboard/wallet-pnl': { account_scope: scope, as_of: now, windows: { '7d': wallet, '30d': wallet } },
		'/api/health': { status: 'ok', issues: [], details: live ? { queues: {
			agent_running: 2, agent_pending: 4, brain_running: 0, brain_pending: 1,
		} } : {} },
		'/api/scheduler': [], '/api/dashboard/funnel': [{ state: 'paper', count: 2 }, { state: 'quick_screen', count: 12 }],
		'/api/agents/provider-health': { warnings: [] },
		'/api/paper/summary': {
			totals: { ...partial, measured_count: 4, session_count: 2, open_count: 1, closed_count: 6 },
			sessions: [
				{ session_id: 'p1', strategy_id: 'S3', strategy_name: 'Momentum', symbol: 'ETH/USDT',
					timeframe: '4h', open_count: 1, closed_count: 3, realized_pnl_usd: 23 },
				{ session_id: 'p2', strategy_id: 'S4', strategy_name: 'Reversal', symbol: 'BTC/USDT',
					timeframe: '1h', open_count: 0, closed_count: 3, realized_pnl_usd: 120, ...partial },
			],
		},
	};
	await page.route('**/api/**', route => {
		const path = new URL(route.request().url()).pathname;
		return path in fixtures ? route.fulfill({ json: fixtures[path] }) : route.fallback();
	});
	await page.goto('/');
	await expect(page.getByTestId('dashboard')).toBeVisible();
	return errors;
}

async function fits(page: Page) {
	expect(await page.getByTestId('dashboard').evaluate(el =>
		Math.max(el.scrollWidth - el.clientWidth, el.getBoundingClientRect().right - innerWidth))).toBeLessThanOrEqual(1);
}

test('live dashboard keeps account context while inspecting performance and positions', async ({ page }) => {
	const errors = await openDashboard(page, true);
	const home = page.getByTestId('dashboard');
	await expect(home.getByTestId('live-positions')).toContainText('SOL');
	await expect(home.getByRole('link', { name: /Agent tasks/ })).toContainText('2 running · 4 queued');
	const chart = home.getByTestId('live-pnl');
	await expect(chart.getByRole('button', { name: /View strategy closes/ })).toBeVisible();
	await fits(page);
	await chart.getByRole('slider').press('ArrowLeft');
	await expect(chart.getByRole('slider')).toHaveAttribute('aria-valuetext', /8\.00/);
	await chart.getByRole('button', { name: /View strategy closes/ }).click();
	await expect(chart).toContainText('$23.00');
	const views = home.getByRole('group', { name: 'Dashboard view' });
	await views.getByRole('button', { name: 'Strategies' }).click();
	const strategies = home.getByTestId('live-strategies');
	await expect(strategies).toContainText('Trend continuation');
	await home.getByLabel('Search live strategies').fill('btc');
	await expect(strategies).not.toContainText('Trend continuation');
	await expect(strategies).toContainText('Range breakout');
	await expect(chart).toContainText('$23.00');
	await page.setViewportSize({ width: 320, height: 800 });
	for (const [tab, panel] of Object.entries({ Strategies: 'live-strategies', Fills: 'recent-fills',
		Wallets: 'wallet-capacity', Operations: 'ops-footer', Positions: 'live-positions' })) {
		await views.getByRole('button', { name: tab }).click();
		await expect(home.getByTestId(panel)).toBeVisible();
		await fits(page);
	}
	expect(errors).toEqual([]);
});

test('paper sessions link to the desk and preserve unknown results and queue counts', async ({ page }) => {
	const errors = await openDashboard(page, false);
	const home = page.getByTestId('dashboard');
	const paper = home.getByTestId('no-live');
	await expect(paper.getByRole('link', { name: /Momentum/ })).toHaveAttribute('href', '/paper-trades?select=p1&deskStrategy=S3');
	await expect(paper).toContainText('1 of 3 closes measured');
	await expect(paper).not.toContainText('120.00');
	await expect(home.getByTestId('account-tiles')).toHaveCount(0);
	await expect(home.getByRole('link', { name: /Brain cycles/ })).toContainText('Counts unavailable');
	await fits(page);
	await page.setViewportSize({ width: 320, height: 800 });
	await fits(page);
	expect(errors).toEqual([]);
});
