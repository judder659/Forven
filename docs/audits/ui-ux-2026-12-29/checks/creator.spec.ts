import { test, expect } from 'playwright/test';
import { prepare, record } from './helpers';

test('20a · reopening the library should preserve the revision being edited', async ({ page }) => {
	await prepare(page);
	let version = 1;
	await page.route('**/api/strategy-library?*', route => route.fulfill({ json: { strategies: [{
		id: 'lib_audit', name: 'Audit draft', kind: 'code', code: '# inert fixture', description: '',
		symbol: version === 1 ? 'BTC/USDT' : 'ETH/USDT', timeframe: '1h', status: 'draft', version,
		params: {
			execution_profile: { sizing_mode: 'full', risk_per_trade: 0.02, fixed_size: 1000, atr_stop_multiplier: 2,
				kelly_multiplier: 0.5, kelly_lookback: 100, stop_loss_pct: null, take_profit_pct: null,
				trailing_stop_pct: null, time_stop_bars: null },
			leverage: 1, trade_mode: 'long_only',
			_creator_context: { start: '2025-01-01', end: '2025-12-31', initial_capital: 10000, fee_bps: 10, slippage_bps: 5 },
		},
	}] } }));
	await page.route('**/api/strategy-library/lib_audit', route =>
		route.fulfill({ status: 409, json: { detail: 'Audit intercepted the overwrite' } }));
	await page.goto('/strategy-creator');
	const open = page.getByRole('button', { name: 'Open…', exact: true });
	const dialog = page.getByRole('dialog', { name: 'Open a strategy' });
	await open.click();
	await expect(dialog).toContainText('BTC/USDT 1h · v1');
	await page.getByTestId('library-open-lib_audit').click();
	const name = page.getByLabel('strategy name', { exact: true });
	await expect(name).toHaveValue('Audit draft');
	await expect(page.getByText('Saved · v1 · draft', { exact: true })).toBeVisible();
	await name.fill('Local edit');
	await expect(page.getByText('Unsaved changes', { exact: true }).filter({ visible: true })).toBeVisible();

	// Another editor changed the market. Browse the new list without opening v2.
	version = 2;
	await open.click();
	await expect(dialog).toContainText('ETH/USDT 1h · v2');
	await dialog.getByRole('button', { name: 'Close' }).click();
	await expect(page.getByLabel('symbol', { exact: true })).toHaveValue('BTC/USDT');
	await page.getByRole('button', { name: 'Save', exact: true }).click();
	const capture = page.waitForRequest(req => req.method() === 'PUT' && req.url().endsWith('/strategy-library/lib_audit'));
	await page.getByRole('button', { name: /Overwrite.*Local edit/ }).click();
	const body = (await capture).postDataJSON();
	expect(body).toMatchObject({ name: 'Local edit', symbol: 'BTC/USDT' });
	await record('20a', `Opened BTC v1, browsed ETH v2, intercepted BTC overwrite with expected_version=${body.expected_version}`,
		body.expected_version !== 1, page);
});

test('20b · failed market refresh should identify or remove the previous preview', async ({ page }) => {
	await prepare(page);
	const stats = { trades: 3, win_rate: 2 / 3, profit_factor: 2, max_drawdown: 0.05, avg_trade: 0.04, exposure: 0.5 };
	const error = 'Synthetic ETH preview unavailable';
	await page.route('**/api/backtests/preview-chart', route => {
		const { symbol } = route.request().postDataJSON();
		if (symbol === 'ETH/USDT') return route.fulfill({ status: 422, json: { detail: error } });
		expect(symbol).toBe('BTC/USDT');
		return route.fulfill({ json: {
			bars: [], main_indicators: [], sub_indicators: [], warnings: [], trades: [],
			vitals: { traps: [], in_sample: { ...stats, net_return: 0.03 }, out_of_sample: { ...stats, net_return: 0.123 } },
		} });
	});
	await page.goto('/strategy-creator');
	const symbol = page.getByLabel('symbol', { exact: true });
	const previous = page.getByTestId('vitals').getByText('+12.3%', { exact: true });
	await expect(symbol).toHaveValue('BTC/USDT');
	await expect(previous).toBeVisible();
	await symbol.fill('ETH/USDT');
	const preview = page.getByRole('region', { name: 'Preview', exact: true });
	await expect(preview.getByText(error)).toBeVisible();
	await expect(symbol).toHaveValue('ETH/USDT');
	const retained = await previous.isVisible();
	const copy = await preview.or(page.getByTestId('vitals')).allInnerTexts();
	const labelled = /last valid|previous|stale|BTC\/USDT/i.test(copy.join(' '));
	await preview.getByText(error).scrollIntoViewIfNeeded();
	await record('20b', `ETH preview failed, BTC +12.3% still visible = ${retained}, earlier result identified = ${labelled}`,
		retained && !labelled, page);
});
