import { expect, test } from 'playwright/test';

test('paper desk keeps strategy selection, lifetime performance and portfolio risk in sync', async ({ page }, info) => {
	const errors: string[] = [];
	page.on('pageerror', error => errors.push(error.message));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await page.routeWebSocket('**/*', () => {});
	const hour = 3_600_000;
	const now = Math.floor(Date.now() / hour) * hour;
	const time = (hours: number) => new Date(now - hours * hour).toISOString();
	const sessions = ['BTC', 'ETH'].map((asset, index) => ({
		id: asset, strategy_id: 'S0000' + (index + 1), strategy_name: index ? 'Range breakout' : 'Trend following',
		timeframe: '1h', symbol: asset + '/USDT', current_price: 100, status: 'position_open', trade_mode: 'both',
		capital: index ? 9994 : 10030, initial_capital: 10000,
		position: {
			id: asset + '-1', symbol: asset + '/USDT', size: index ? 1 : 2, side: index ? 'short' : 'long',
			current_price: 100, entry_price: 95, stop_loss_price: index ? 105 : 97, take_profit_price: index ? 90 : 108,
			entry_time: time(3), unrealized_pnl: index ? -5 : 10, position_review: 'a'.repeat(64),
		},
	}));
	const bars = Array.from({ length: 144 }, (_, i) => {
		const price = 94 + i / 24 + Math.sin(i * 0.24);
		return { timestamp: time(143 - i), open: price, close: price + Math.sin(i) / 2, high: price + 0.6, low: price - 0.6, volume: 10 + i % 7 };
	});
	const fills = sessions.map(({ strategy_id }, i) => ({
		id: String(i), strategy_id, status: 'CLOSED', opened_at: time(1000), closed_at: time(i ? 20 : 900),
		net_pnl_usd: i ? -1 : 20, measurement_status: 'complete',
	}));
	const replies: Record<string, unknown> = {
		'/api/settings': { setup_wizard_completed_at: '2026-01-01' },
		'/api/paper/sessions': sessions,
		'/api/dashboard/paper-fleet': { strategies: [], realized: { all: { closed: 2, net_pnl_usd: 19 } } },
		'/api/trading/fills': { mode: 'paper', truncated: false, fills },
		'/api/trading/journal': { mode: 'paper', generated_at: new Date().toISOString(), window_days: 30, truncated: false, events: [{ strategy_id: 'S00001', kind: 'opened', asset: 'BTC', price: 95, at: time(3) }] },
	};
	await page.route(url => url.pathname.startsWith('/api/') &&
		!['/api/health/access', '/api/portfolio/pool/status'].includes(url.pathname), route => {
		const path = new URL(route.request().url()).pathname;
		if (route.request().method() !== 'GET') errors.push(path);
		if (path === '/api/dashboard') {
			return route.fulfill({ json: { prices: { BTC: 100, ETH: 100 }, prices_as_of: Date.now() / 1000 } });
		}
		if (path.endsWith('/chart')) return route.fulfill({ json: { bars } });
		if (path === '/api/trading/journal') {
			const strategy_id = new URL(route.request().url()).searchParams.get('strategy_id');
			const journal = replies[path] as { events: Array<{ strategy_id: string }> };
			return route.fulfill({ json: { ...journal, strategy_id, events: journal.events.filter(row => !strategy_id || row.strategy_id === strategy_id) } });
		}
		if (path in replies) return route.fulfill({ json: replies[path] });
		return route.fulfill({ status: 503, json: { detail: 'Offline fixture' } });
	});
	await page.setViewportSize({ width: 1440, height: 1100 });
	await page.goto('/paper-trades?select=BTC');
	const desk = page.getByTestId('trading-desk-paper');
	const card = desk.getByTestId('desk-position-card');
	const chart = desk.getByTestId('desk-chart');
	const blotter = desk.getByTestId('desk-blotter');
	await expect(chart.locator('canvas').first()).toBeVisible();
	await expect(card).toContainText('+$4.00');
	await expect(desk.getByTestId('desk-account')).toContainText('$11.00');
	await blotter.getByRole('button', { name: /^Total P&L/ }).click();
	await expect(blotter.getByTestId('desk-rail-result').first()).toContainText('+$30.00');
	if (process.env.FORVEN_E2E_CAPTURE === '1') await page.screenshot({ path: info.outputPath('paper.png') });
	await chart.getByRole('button', { name: 'EMA 12' }).click();
	await expect(chart.getByRole('button', { name: 'EMA 12' })).toHaveAttribute('aria-pressed', 'false');
	await chart.getByRole('button', { name: /Decisions/ }).click();
	await expect(blotter.getByTestId('desk-journal')).toContainText('Opened');
	await chart.getByLabel('Chart strategy').selectOption('ETH');
	await expect(card).toContainText('Short');
	await chart.getByLabel('Chart strategy').selectOption('BTC');
	await expect(card).toContainText('Long');
	await blotter.getByRole('tab', { name: /^Positions/ }).click();
	await blotter.getByRole('button', { name: 'All paper' }).click();
	await expect(blotter.getByRole('row').filter({ hasText: 'BTC' })).toContainText('$6.00');
	await blotter.getByRole('tab', { name: /^Orders/ }).click();
	await expect(blotter.getByRole('row').filter({ hasText: 'BTC' })).toHaveCount(2);
	await expect(blotter).toContainText('Paper exits');
	await blotter.getByRole('tab', { name: /^Positions/ }).click();
	await blotter.getByRole('row').filter({ hasText: 'ETH' }).getByRole('button', { name: 'Close' }).click();
	await expect(page.getByTestId('desk-confirm')).toContainText('ETH');
	await page.keyboard.press('Escape');
	await expect(card).toContainText('Short');
	await blotter.getByRole('tab', { name: /^Strategies/ }).click();
	await desk.getByRole('button', { name: /Stress test/ }).click();
	await expect(desk.getByTestId('desk-stress')).toContainText('−$5.00');
	await desk.getByRole('button', { name: 'Portfolio', exact: true }).click();
	const history = desk.getByRole('region', { name: 'Portfolio history' });
	await expect(history.locator('canvas').first()).toBeVisible();
	await expect(history).toContainText('+$19.00');
	await history.getByRole('button', { name: '1D' }).click();
	await expect(history).toContainText('Not enough recorded points');
	await desk.getByRole('button', { name: /Trading desk/ }).click();
	await expect(card).toContainText('Short');
	await page.setViewportSize({ width: 1280, height: 850 });
	await expect(blotter.getByRole('button', { name: /^Total P&L/ })).toBeVisible();
	await page.setViewportSize({ width: 390, height: 850 });
	for (const panel of [card, chart, blotter, desk.getByTestId('desk-portfolio-risk')]) {
		await expect.poll(() => panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth)).toBe(true);
	}
	expect(errors).toEqual([]);
	await page.unrouteAll({ behavior: 'wait' });
});
