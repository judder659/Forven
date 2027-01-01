import { expect, test, type Page } from 'playwright/test';

test.beforeEach(async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', r => r.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
});

test.afterEach(async ({ page }) => page.unrouteAll({ behavior: 'wait' }));

test('only a disarmed supervised installation labels the tab through late title changes', async ({ page }) => {
	let armed = false;
	await page.route(/\/api\/health(?:\?.*)?$/, r => r.fulfill({
		json: { status: 'ok', supervised_paper: true, mainnet_armed: armed },
	}));
	await page.goto('/paper-trades');
	await expect(page.getByTestId('supervised-paper')).toBeVisible();
	await expect(page).toHaveTitle(/^Supervised paper \| Paper Trades/);
	await page.evaluate(() => { document.title = 'Late strategy name · Lab'; });
	await expect(page).toHaveTitle('Supervised paper | Late strategy name · Lab');
	armed = true;
	const checked = page.waitForResponse(/\/api\/health(?:\?.*)?$/);
	await page.reload();
	await checked;
	await expect(page.getByTestId('supervised-paper')).toHaveCount(0);
	await expect(page).not.toHaveTitle(/Supervised paper/);
});

async function shell(page: Page, options: { failed?: boolean; paused?: boolean; withCap?: boolean } = {}) {
	const account = {
		network: 'mainnet', account_scope: 'a'.repeat(64), source: 'exchange',
		accountValue: 2000, synced_at: new Date().toISOString(),
	};
	const dashboard = {
		system_mode: 'manual', system_mode_at: '2026-01-01', daemon_running: true,
		paused: !!options.paused, account, live_bot_count: 0, live_strategy_count: 0, execution_mode: 'paper',
		trading_allowed: !options.paused, trading_reason: options.paused ? 'Paused' : 'OK',
	};
	const risk = {
		system_paused: !!options.paused, daily_loss_halt: false, kill_switch_active: false,
		portfolio_budget_live: options.withCap ? {
			enabled: true, equity_available: true, capital_slice: { slice_usd: 500, cohort_size: 4 },
			strategy_sizing: [{ strategy_id: 'S100', manual_usd: 320.25, effective_usd: 320.25, mode: 'manual', slice_usd: 500 }],
		} : undefined,
	};
	await page.route(/\/api\/system\/heartbeat(?:\?.*)?$/, r => r.fulfill(options.failed
		? { status: 503, json: { detail: 'offline' } }
		: { json: { dashboard, risk, nav_indicators: {}, open_trades: [], unavailable: [] } }));
	await page.route('**/api/system/status', r => r.fulfill({ json: dashboard }));
	await page.route('**/api/dashboard', r => r.fulfill({ json: dashboard }));
	await page.route('**/api/risk', r => r.fulfill({ json: risk }));
}

test('an unavailable heartbeat shows a retry and never invents paper or autonomy', async ({ page }) => {
	const options = { failed: true };
	await shell(page, options);
	// Start the warning assertion after the first failed heartbeat. A cold
	// page can spend most of the assertion window loading the application.
	const [heartbeat] = await Promise.all([
		page.waitForResponse(/\/api\/system\/heartbeat(?:\?.*)?$/),
		page.goto('/lab/backtests'),
	]);
	expect(heartbeat.status()).toBe(503);
	const header = page.getByTestId('global-control-strip');
	await expect(page.getByTestId('shell-stale')).toContainText(/could not refresh|unavailable/i);
	await expect(header).not.toContainText(/Paper ·/i);
	const mode = header.getByRole('button', { name: 'Automation mode' });
	await expect(mode).toContainText('Mode unknown');
	await mode.click();
	await expect(header.getByRole('button', { name: 'Auto', exact: true })).toBeDisabled();
	await mode.click();
	await expect(page.getByTestId('emergency-halt-btn')).toBeEnabled();
	options.failed = false;
	await page.getByTestId('shell-stale').getByRole('button', { name: 'Retry' }).click();
	await expect(page.getByTestId('shell-stale')).toHaveCount(0);
	await expect(header).toContainText(/Paper.*mainnet configured/i);
	await mode.click();
	await expect(header.getByRole('button', { name: 'Manual', exact: true })).toHaveAttribute('aria-pressed', 'true');
});

for (const width of [390, 1440]) {
	test(`an emergency review at ${width}px reports partial closure without duplicate submits`, async ({ page }) => {
		await page.setViewportSize({ width, height: 844 });
		await shell(page);
		let submits = 0;
		let finish!: () => void;
		const waitForClick = new Promise<void>(done => finish = done);
		await page.route(/\/api\/(?:forven\/)?emergency-halt$/, async r => {
			submits++;
			expect(r.request().postDataJSON()).toEqual({ confirm: true });
			await waitForClick;
			await r.fulfill({ json: {
				ok: false, system_paused: true, closed: [{ coin: 'BTC', size: 1, side: 'sell' }],
				open_live_rows: 1, unconfirmed_count: 1, requires_reconciliation: true,
				error: 'Trading paused. Verify every wallet at the venue and reconcile Live Trades before resuming.',
			} });
		});
		try {
			await page.goto('/risk?scope=paper');
			const button = page.getByTestId('emergency-halt-btn');
			const dialog = page.getByRole('dialog', { name: /emergency halt/i });
			await expect(page.getByTestId('global-control-strip')).toContainText(/mainnet configured/i);
			await button.click();
			await expect(dialog).toContainText(/mainnet.*real money/i);
			await expect(dialog).toContainText(/all configured wallets/i);
			await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused();
			await page.keyboard.press('Shift+Tab');
			await expect(dialog.getByRole('button', { name: /pause.*close/i })).toBeFocused();
			await page.keyboard.press('Escape');
			await expect(dialog).toHaveCount(0);
			await expect(button).toBeFocused();
			expect(submits).toBe(0);
			await button.click();
			await expect(dialog).toContainText(/paper positions/i);
			await dialog.getByRole('button', { name: /pause.*close/i }).click();
			await expect.poll(() => submits).toBe(1);
			await page.keyboard.press('Escape');
			await page.keyboard.press('Enter');
			await expect(dialog).toBeVisible();
			finish();
			await expect(dialog.getByRole('alert')).toContainText('Verify every wallet');
			await expect(dialog).toContainText(/1 confirmed close/i);
			await expect(dialog).toContainText(/1 .*unconfirmed/i);
			await expect(dialog.getByRole('link', { name: 'Review live positions' })).toHaveAttribute('href', '/live-trades');
			await expect(dialog.getByRole('button', { name: /pause.*close/i })).toHaveCount(0);
			expect(submits).toBe(1);
			const bounds = await dialog.boundingBox();
			expect(bounds && bounds.x >= 0 && bounds.x + bounds.width <= width).toBe(true);
		} finally {
			finish();
		}
	});
}

test('a changed halt at confirmation requires fresh review and sends no reset', async ({ page }) => {
	await shell(page, { paused: true });
	let sent = 0;
	await page.route('**/api/system/trading/reset', r => {
		sent++;
		return r.fulfill({ json: { ok: true } });
	});
	await page.goto('/lab/backtests');
	await page.getByTestId('trading-halted-banner').getByRole('button', { name: 'Reset Halt' }).click();
	await page.route('**/api/risk', r => r.fulfill({ json: { system_paused: true, kill_switch_active: true } }));
	const dialog = page.getByRole('dialog', { name: /Reset Trading Halt/i });
	await dialog.getByRole('button', { name: 'Reset halt' }).click();
	await expect(dialog.getByRole('alert')).toContainText(/changed/i);
	expect(sent).toBe(0);
});

test('mode review cannot overwrite a newer operator change', async ({ page }) => {
	await shell(page);
	let changes = 0;
	await page.route('**/api/system/mode', r => {
		if (r.request().method() === 'POST') changes++;
		return r.fulfill({ json: { ok: true, system_mode: 'auto' } });
	});
	await page.goto('/lab/backtests');
	await page.getByTestId('global-control-strip').getByRole('button', { name: 'Automation mode' }).click();
	await page.getByTestId('global-control-strip').getByRole('button', { name: 'Auto', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: 'Switch to Auto mode' });
	await expect(dialog).toContainText(/generate ideas/i);
	await page.route('**/api/system/status', r => r.fulfill({ json: {
		system_mode: 'manual', system_mode_at: '2026-01-02',
	} }));
	await dialog.getByRole('button', { name: 'Switch to Auto' }).click();
	await expect(dialog.getByRole('alert')).toContainText('Autonomy changed');
	expect(changes).toBe(0);
});

test('changing a position cap requires exact cents, a second review and the original wallet', async ({ page }) => {
	await shell(page, { withCap: true });
	const changes: unknown[] = [];
	await page.route('**/api/strategies/S100/live-ceiling', r => {
		const body = r.request().postDataJSON();
		changes.push([r.request().headers()['x-forven-account-scope'], body]);
		return r.fulfill({ json: { ok: true, strategy_id: 'S100', ceiling: body.ceiling_usd === null ? null : body } });
	});
	await page.goto('/risk?scope=live');
	await page.getByRole('navigation', { name: 'Risk sections' }).getByText('Positions & Caps').click();
	await page.getByRole('button', { name: 'Edit', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: 'Set a position cap' });
	const input = dialog.getByLabel('Maximum position per asset (USD)');
	await expect(input).toHaveValue('320.25');
	for (const bad of ['', '0.001', '150.015', '-1', '1e300']) {
		await input.fill(bad);
		await expect(dialog.getByRole('button', { name: 'Review amount' })).toBeDisabled();
	}
	await input.fill('100.29');
	await dialog.getByRole('button', { name: 'Review amount' }).click();
	await expect(dialog).toContainText('$100.29');
	await expect(dialog).toContainText('$320.25');
	expect(changes).toHaveLength(0);
	await dialog.getByRole('button', { name: 'Save cap' }).click();
	await expect(dialog.getByRole('status')).toContainText('$100.29');
	expect(changes).toEqual([['a'.repeat(64), { ceiling_usd: 100.29 }]]);
	await dialog.getByRole('button', { name: 'Done' }).click();
	await page.getByRole('button', { name: 'Use system', exact: true }).click();
	const remove = page.getByRole('dialog', { name: 'Remove the position cap' });
	await expect(remove).toContainText(/may increase/i);
	await remove.getByRole('button', { name: 'Cancel' }).click();
	expect(changes).toHaveLength(1);
});

test('settings uses the same confirmed automation mode as the header', async ({ page }) => {
	const options = { failed: true };
	await shell(page, options);
	const changes: unknown[] = [];
	await page.route('**/api/system/mode', async route => {
		if (route.request().method() === 'POST') {
			changes.push(route.request().postDataJSON());
			await route.fulfill({ status: 409, json: { detail: 'Autonomy changed. Review the current mode before switching.' } });
		} else {
			await route.fulfill({ json: { system_mode: 'manual', system_mode_at: '2026-01-01' } });
		}
	});
	await page.goto('/settings#automation/automation-mode');
	const card = page.getByTestId('system-mode-card');
	const auto = card.getByRole('button', { name: /^Auto\b/i });
	await expect(card).toBeVisible();
	await expect(page.getByTestId('shell-stale')).toBeVisible();
	await expect(auto).toBeDisabled();
	await expect(card.getByText('Active', { exact: true })).toHaveCount(0);
	options.failed = false;
	await page.getByTestId('shell-stale').getByRole('button', { name: 'Retry' }).click();
	await expect(card.getByRole('button', { name: /^Manual\b/i })).toHaveAttribute('aria-pressed', 'true');
	await expect(card).toContainText(/stop checks/i);
	await auto.click();
	const dialog = page.getByRole('dialog', { name: 'Switch to Auto mode' });
	await expect(dialog).toBeVisible();
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	expect(changes).toEqual([]);
	await auto.click();
	await dialog.getByRole('button', { name: 'Switch to Auto' }).click();
	await expect(dialog.getByRole('alert')).toContainText('Autonomy changed');
	expect(changes).toEqual([{ mode: 'auto', reviewed: { system_mode: 'manual', system_mode_at: '2026-01-01' } }]);
	await dialog.getByRole('button', { name: 'Done' }).click();
	await expect(card.getByRole('button', { name: /^Manual\b/i })).toHaveAttribute('aria-pressed', 'true');
});
