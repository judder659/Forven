import { expect, test, type Page } from 'playwright/test';
import { fixtureCensus, fixtureStorage, fixtureCatalog } from '../src/lib/api/dataManagerFixtures';

test.beforeEach(async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', route => route.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
});

test.afterEach(async ({ page }) => page.unrouteAll({ behavior: 'wait' }));

async function fits(page: Page, id: string) {
	const root = page.getByTestId(id);
	await expect(root).toBeVisible();
	expect(await root.evaluate(el => Math.max(el.scrollWidth - el.clientWidth, el.getBoundingClientRect().right - innerWidth)), id).toBeLessThanOrEqual(1);
}

test('research pages keep editing, data navigation and run controls reachable on phones', async ({ page }) => {
	const errors: string[] = [];
	page.on('pageerror', error => errors.push(error.message));
	// These counts depend on the time within each candle, so use the fixture's fixed clock.
	await page.route(/\/api\/data\/sla(?:\?.*)?$/, route => route.fulfill({ json: fixtureCensus() }));
	await page.route('**/api/data/storage', route => route.fulfill({ json: fixtureStorage() }));
	await page.route('**/api/data/catalog?*', route => {
		const params = new URL(route.request().url()).searchParams;
		return route.fulfill({ json: fixtureCatalog({ tier: params.getAll('tier'), state: params.getAll('state') }) });
	});
	for (const [path, id] of [['/data', 'data-manager'], ['/backtest/new', 'manual-backtest'], ['/strategy-creator', 'strategy-creator']]) {
		await page.setViewportSize({ width: 1440, height: 970 });
		await page.goto(path);
		if (path === '/data') await expect(page.getByTestId('tier-paper')).toContainText('4 fresh');
		if (path === '/backtest/new') await expect(page.locator('#bt-strategy option').nth(1)).toBeAttached();
		if (path === '/strategy-creator') await expect(page.getByLabel('strategy name', { exact: true })).toHaveValue('RSI Mean Reversion');
		await fits(page, id);
		for (const width of [768, 320]) {
			await page.setViewportSize({ width, height: 844 });
			await fits(page, id);
		}
		const root = page.getByTestId(id);
		if (path === '/data') {
			await expect(root.getByRole('navigation', { name: 'Data Manager sections' }).getByRole('link', { name: 'Catalog' })).toHaveAttribute('href', '/data/catalog');
			await root.getByLabel('Filter problems by tier').selectOption('paper');
			await expect(root.getByTestId('attention-paper')).toContainText('SOL/USDT');
			await expect(root.getByTestId('attention-idle')).toHaveCount(0);
			await root.getByTestId('dm-jobs-indicator').click();
			await expect(page.getByRole('dialog')).toBeVisible();
			await page.keyboard.press('Escape');
		} else if (path === '/backtest/new') {
			await expect(root.getByRole('button', { name: 'Run backtest', exact: true })).toBeDisabled();
			await expect(root.getByRole('link', { name: 'Backtest history' })).toHaveAttribute('href', '/lab/backtests');
		} else {
			const views = root.getByRole('group', { name: 'Creator view' });
			await views.getByRole('button', { name: 'Review' }).click();
			await expect(views.getByRole('button', { name: 'Review' })).toHaveAttribute('aria-pressed', 'true');
			await fits(page, id);
			await views.getByRole('button', { name: 'Edit' }).click();
			await expect(root.getByRole('group', { name: 'editor' })).toBeVisible();
		}
	}
	expect(errors).toEqual([]);
});

test('backtest history exposes run details and preserves the selected sort and report', async ({ page }) => {
	const results = [12.8, -3.45, 0, null, 8.19, 4.77, -2.56, 2.37].map((total_return, i) => ({
		id: 'BT-example-run-' + i, job_id: 'job-' + i, strategy_id: 'S0000' + i, lifecycle_strategy_id: 'S0020' + i,
		strategy_name: ['Donchian breakout', 'Trend pullback', 'Range reversal', 'Volatility expansion'][i % 4],
		symbol: ['BTC/USDT', 'SOL/USDT', 'LINK/USDT'][i % 3], timeframe: i % 2 ? '1h' : '4h',
		result_type: 'backtest', created_at: '2026-10-13T14:03:00Z', start: '2025-01-01', end: '2025-12-31',
		engine_version: i === 1 ? 9 : 11, total_return, profit_factor: 1.71, backtest_months: 12,
		verdict: total_return == null ? 'Insufficient Data' : total_return > 0 ? 'Promising' : 'Weak',
		max_drawdown: 4.2, win_rate: 53, total_trades: 68, sharpe_ratio: total_return == null ? null : total_return / 8,
	}));
	await page.route('**/api/backtest-history?*', route => route.fulfill({ json: {
		items: results, total: results.length, offset: 0, current_engine_version: 11,
		symbols: ['BTC/USDT', 'SOL/USDT', 'LINK/USDT'], types: ['backtest'], remote_capped: false,
	} }));
	await page.setViewportSize({ width: 1440, height: 970 });
	await page.goto('/lab/backtests');
	const home = page.getByTestId('backtest-history');
	await expect(home).toContainText('4 positive');
	await expect(home).toContainText('1 flat');
	await expect(home).toContainText('1 unavailable');
	await expect(home).toContainText('Historical · Weak');
	await fits(page, 'backtest-history');
	await home.getByRole('button', { name: 'Run details for BT-example-run-0' }).click();
	await expect(home.getByRole('link', { name: 'Open full report' })).toHaveAttribute('href', '/lab/strategy/S00200?returnTo=%2Flab%2Fbacktests&resultId=BT-example-run-0');
	await expect(home).toContainText('job-0');
	await page.setViewportSize({ width: 320, height: 844 });
	await fits(page, 'backtest-history');
	const updated = page.waitForResponse(response => new URL(response.url()).searchParams.get('sort') === 'profit_factor');
	await home.getByLabel('Sort backtests by').selectOption('profit_factor');
	await updated;
	await expect(home.getByText('job-0')).toBeVisible();
	await page.reload();
	await expect(home.getByLabel('Sort backtests by')).toHaveValue('profit_factor');
	await expect(home.getByText('job-0')).toBeVisible();
});
