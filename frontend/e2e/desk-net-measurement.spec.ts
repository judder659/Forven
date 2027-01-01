import { expect, test } from 'playwright/test';

test('paper desk shows incomplete net results at phone and desktop widths', async ({ page }) => {
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await page.routeWebSocket('**/*', () => {});
	const session = {
		id: 'session-a', strategy_id: 'S00001', strategy_name: 'Alpha', timeframe: '1h',
		symbol: 'BTC/USDT', current_price: 101, status: 'watching', trade_mode: 'both',
		capital: 10_012, initial_capital: 10_000,
	};
	const trades = {
		closed: 2, wins: 1, losses: 0, failed: 0, win_rate: 1, net_pnl_usd: null,
		measurement_status: 'partial', measured_count: 1, incomplete_count: 1, measured_net_pnl_usd: 12,
	};
	const strategy = {
		...session, state: 'watching', open_trade_ids: [], trades, blocked_entries: { count: 0 },
		backtest_oos: { total_trades: 100, win_rate: 0.5, backtest_months: 12 },
	};
	const fill = {
		strategy_id: session.strategy_id, status: 'CLOSED', direction: 'long', asset: 'BTC',
		opened_at: '2026-10-19T08:00:00Z', closed_at: '2026-10-19T10:00:00Z',
	};
	const replies: Record<string, unknown> = {
		'/api/settings': { setup_wizard_completed_at: '2026-01-01' },
		'/api/paper/sessions': [session],
		'/api/dashboard/paper-fleet': {
			strategies: [strategy], realized: { '7d': trades, '30d': trades, all: trades }, recent_fills: [],
		},
		'/api/trading/fills': {
			mode: 'paper', truncated: false,
			fills: [
				{ ...fill, id: 't1', net_pnl_usd: 12, measurement_status: 'complete' },
				{ ...fill, id: 't2', net_pnl_usd: null, measurement_status: 'unavailable' },
			],
		},
		'/api/trading/journal': { events: [] },
	};
	await page.route((url) => url.pathname.startsWith('/api/') &&
		!['/api/health/access', '/api/portfolio/pool/status'].includes(url.pathname), (route) => {
		const path = new URL(route.request().url()).pathname;
		if (route.request().method() === 'GET' && path in replies) return route.fulfill({ json: replies[path] });
		return route.fulfill({ status: 503, json: { detail: 'Offline test' } });
	});
	await page.goto('/paper-trades');
	const coverage = '1 of 2 closes measured';
	const account = page.getByTestId('desk-account');
	const rail = page.getByTestId('desk-rail-item');
	const fills = page.getByTestId('desk-fills');
	await expect(account).toContainText(coverage);
	await expect(account).not.toContainText('100%');
	const blotter = page.getByTestId('desk-blotter');
	await expect(blotter.getByRole('tab', { name: /^Positions/ })).toHaveAttribute('aria-selected', 'true');
	await blotter.getByRole('tab', { name: /^Strategies/ }).click();
	await expect(rail).not.toContainText('of 2 won');
	for (const width of [390, 1440]) {
		await page.setViewportSize({ width, height: 900 });
		if (width === 390) await blotter.getByRole('button', { name: 'More views' }).click();
		for (const [tab, notice] of [
			['Strategies', account.getByText(coverage, { exact: true }).first()],
			['Strategies', rail.getByText(coverage, { exact: true })],
			['Fills', fills.getByText('Net unavailable').filter({ visible: true }).first()],
		] as const) {
			await blotter.getByRole('tab', {name: new RegExp('^' + tab)}).click();
			await expect(notice).toBeVisible();
			await expect.poll(() => notice.evaluate((node) => {
				const box = node.getBoundingClientRect();
				return box.left >= 0 && box.right <= window.innerWidth && node.scrollWidth <= node.clientWidth + 1;
			})).toBe(true);
		}
	}
	await page.unrouteAll({ behavior: 'wait' });
});
