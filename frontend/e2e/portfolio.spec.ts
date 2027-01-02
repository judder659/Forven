import { expect, test, type Page, type TestInfo } from 'playwright/test';

const path = '/risk?scope=live&portfolio=replay#portfolio';

async function prepare(page: Page) {
	const errors: string[] = [];
	const writes: string[] = [];
	page.on('request', request => {
		const url = new URL(request.url());
		if (url.pathname.startsWith('/api/') && !['GET', 'OPTIONS', 'HEAD'].includes(request.method())) writes.push(url.pathname);
	});
	page.on('pageerror', e => errors.push(e.message));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	const settings = await page.request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/*', async r => {
		const url = new URL(r.request().url());
		if (url.hostname !== '127.0.0.1' || !['4173', '8017'].includes(url.port)) return r.abort();
		if (url.pathname === '/api/settings') return r.fulfill({ json });
		if (url.pathname.startsWith('/api/') && !['GET', 'OPTIONS', 'HEAD'].includes(r.request().method())) {
			if (!['/api/portfolio/replays', '/api/portfolio/previews', '/api/portfolio/reconciliations', '/api/portfolio/rehearsals', '/api/portfolio/trials'].includes(url.pathname)) return r.abort();
		}
		return r.continue();
	});
	return { errors, writes };
}

async function inspect(page: Page, info: TestInfo, stage: string) {
	const panel = page.locator('#portfolio');
	if (process.env.FORVEN_E2E_CAPTURE === '1') {
		const target = stage.includes('decision') || stage.includes('tie') ? page.getByTestId('allocation-receipt')
			: stage.includes('quality') ? page.getByTestId('order-quality') : panel;
		await target.evaluate(element => element.scrollIntoView({ block: 'start' }));
		await page.screenshot({ path: info.outputPath(stage + '.png') });
	}
	const layout = await panel.evaluate(node => ({
		width: node.getBoundingClientRect().width,
		viewport: window.innerWidth,
		overflow: node.scrollWidth - node.clientWidth,
	}));
	expect(layout.overflow, stage + ' content overflow').toBeLessThanOrEqual(1);
	expect(layout.width).toBeLessThanOrEqual(layout.viewport + 1);
}

test('walk from a local comparison to a pinned decision and preview only, including mobile', async ({ page }, info) => {
	test.setTimeout(75_000);
	const { errors, writes } = await prepare(page);
	await page.setViewportSize({ width: 1440, height: 960 });
	await page.goto(path);
	const panel = page.locator('#portfolio');
	await panel.getByRole('button', { name: 'Run synthetic example' }).click();
	await expect(panel.getByText('Inconclusive', { exact: true })).toBeVisible({ timeout: 25_000 });
	await panel.getByRole('button', { name: 'Constrained', exact: true }).click();
	await expect(panel.getByText(/16 raw triggers · 16 entry signals · 0 suppressed before sizing/)).toBeVisible();
	await expect(panel.getByText('Exit triggers', { exact: true })).toBeVisible();
	const retired = panel.getByTestId('retired-minimum');
	await retired.getByText(/Retired minimum rule · 4 increases in 12 measurable requests/).click();
	await expect(retired.getByRole('rowheader')).toHaveCount(4);
	await expect(retired).toContainText('0 above full size');
	await inspect(page, info, 'comparison');
	const diagnostics = page.getByTestId('paired-diagnostics');
	await diagnostics.getByText(/Compare the same days/).click();
	await expect(diagnostics.getByRole('rowheader')).toHaveCount(3);
	await expect(diagnostics.getByRole('rowheader', {name: 'Cash'})).toBeVisible();
	await page.setViewportSize({ width: 375, height: 812 });
	await inspect(page, info, 'paired-small');
	await expect(retired).toBeVisible();
	await page.setViewportSize({ width: 1440, height: 960 });
	await panel.getByRole('link', { name: /View decisions/ }).click();
	const feed = page.getByTestId('decision-feed');
	const row = feed.getByRole('link', { name: /A17 · short NEAR/ }).first();
	await expect(row).toBeVisible();
	await row.focus();
	await page.keyboard.press('Enter');
	const receipt = page.getByTestId('allocation-receipt');
	await expect(receipt).toContainText('Below venue minimum');
	await expect(receipt).toBeFocused();
	await expect(panel.getByTestId('portfolio-budget')).toHaveCount(0);
	await expect(receipt).toContainText('5.2');
	await expect(receipt).toContainText('$1.1648');
	await expect(receipt.getByText('No order', {exact: true})).toHaveCount(2);
	await receipt.getByText('Exact quantities', {exact: true}).click();
	await expect(receipt.getByText(/^17\.77777777777777/)).toBeVisible();
	const pinned = page.url();
	await inspect(page, info, 'decision');
	await page.setViewportSize({ width: 390, height: 844 });
	await page.reload();
	await expect(receipt).toContainText('A17');
	await expect(page).toHaveURL(pinned);
	await expect(receipt).toBeInViewport();
	await expect(row).toBeHidden();
	await inspect(page, info, 'decision-small');
	await receipt.getByRole('link', { name: /Preview different limits/ }).click();
	await panel.getByLabel(/Per order in USD/).fill('0.50');
	await panel.getByRole('button', { name: 'Preview limits' }).click();
	await expect(panel.getByRole('table')).toContainText('A31');
	await inspect(page, info, 'draft-small');
	await panel.getByRole('link', { name: /Return to the recorded/ }).click();
	await expect(receipt).toContainText('$1.1648');
	await receipt.getByRole('link', { name: 'Close receipt' }).click();
	await expect(receipt).toHaveCount(0);
	await expect(row).toBeFocused();
	await feed.getByLabel('Strategy', { exact: true }).fill('A31');
	await feed.getByRole('button', { name: 'Apply' }).click();
	await expect(page).toHaveURL(/strategy_id=A31/);
	await expect(row).toHaveCount(0);
	await feed.getByRole('link', { name: /A31 · short DOGE/ }).first().click();
	await expect(receipt).toContainText('Higher-priority allocations');
	await receipt.getByRole('link', { name: /A23/ }).click();
	await expect(receipt).toContainText('A23 · short DOGE');
	await expect(receipt).toContainText('125');
	await expect(receipt).toContainText('$0.90');
	await page.setViewportSize({ width: 320, height: 640 });
	await inspect(page, info, 'tie-narrow');
	expect(writes).toEqual(['/api/portfolio/replays', '/api/portfolio/previews']);
	expect(errors).toEqual([]);
});

test('keeps statement evidence separate from the rolling audit, including unmatched transfers', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/risk?scope=live&portfolio=performance#portfolio');
	const audit = page.getByTestId('wallet-audit');
	await audit.locator('summary').first().click();
	await audit.getByRole('button', { name: 'Check example' }).click();
	await expect(audit.getByRole('status')).toContainText('Simulation · Statement balances');
	await expect(audit).toContainText('7 unique events');
	await expect(audit).toContainText('$4.00');
	await inspect(page, info, 'audit-mobile');
	const response = await page.request.get('/api/portfolio/reconciliations/example');
	const statement = await response.json();
	statement.events.splice(1, 1);
	await audit.getByLabel('Wallet statement').setInputFiles({
		name: 'incomplete.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(statement))
	});
	await audit.getByRole('button', { name: 'Check selected file' }).click();
	await expect(audit.getByRole('status')).toContainText('Transfer unmatched');
	await expect(audit.locator('dl')).toContainText('Unexplained residualUnknown');
	await expect(page.getByTestId('portfolio-performance')).toContainText('Wallet return and rankings remain unavailable');
	expect(writes).toEqual(['/api/portfolio/reconciliations', '/api/portfolio/reconciliations']);
	expect(errors).toEqual([]);
});

test('distinguishes no observations from a held scan and stale telemetry', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	const response = await page.request.get('/api/portfolio/snapshot');
	const initial = await response.json();
	let held = false;
	await page.route('**/api/portfolio/snapshot', async r => {
		if (held) return r.fulfill({status: 503, json: {detail: 'temporarily unavailable'}});
		return r.fulfill({json: {
			...initial, available: true, owner: 'strict', reasons: [], equity_usd: '1000', as_of_ms: Date.now(),
			scope: {...initial.scope, network: 'testnet', wallet: 'anonymous'},
			budget: {...initial.budget, open_usd: '8', reserved_usd: '0.8', remaining_usd: '41.2', limit_usd: '50', utilization: '0.176'},
			latest: {batch_id: 'latest', as_of_ms: 123, complete: true, received: 5, expected: 5, counts: {skipped: 5}}
		}});
	});
	await page.goto('/risk?scope=live&portfolio=exposure#portfolio');
	const panel = page.locator('#portfolio');
	await expect(panel.getByTestId('portfolio-room')).toHaveText('$41.20');
	await expect(panel).toContainText('All 5 skipped');
	await inspect(page, info, 'exposure');
	held = true;
	await page.evaluate(() => window.dispatchEvent(new Event('forven:reconnected')));
	await expect(panel.getByTestId('portfolio-room')).toHaveText('Unknown');
	await expect(panel).toContainText('Current status unknown');
	await expect(panel).toContainText('$8.00');
	held = false;
	await panel.getByRole('button', {name: 'Refresh'}).click();
	await expect(panel.getByTestId('portfolio-room')).toHaveText('$41.20');
	expect(errors).toEqual([]);
	expect(writes).toEqual([]);
});


test('shows the original submission, missing receipt and unresolved amount without authorizing a retry', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	const initial = await (await page.request.get('/api/portfolio/snapshot')).json();
	await page.route('**/api/portfolio/snapshot', r => r.fulfill({json: {
		...initial, available: false, owner: 'strict', entry_permission: 'held', reasons: ['submission_unknown'],
		as_of_ms: Date.now(), scope: {...initial.scope, network: 'testnet', wallet: 'anonymous'},
		budget: {...initial.budget, open_usd: '0', reserved_usd: '0.8', remaining_usd: null, limit_usd: '50',
			gross_usd: '10.8', margin_usd: '10.8', forward_usd: '0.8'},
		wallets: [{book: 'main', equity_usd: '1000', reported_margin_usd: '12.15', local_margin_usd: '10.8',
			charged_usd: '12.15', limit_usd: '800', remaining_usd: null}],
		groups: [{dimension: 'asset', name: 'DOGE', long_usd: '0.8', short_usd: '0', risk_usd: '0.8'}],
		legs: [{trade_id: 'T10', strategy_id: 'S10', stage: 'manual', asset: 'DOGE', book: 'main', side: 'long',
			entry: '0.105', mark: '0.10581', risk_usd: '0.8', stop: '0.1', pending: true, units: '100',
			source: 'manual', claimed_ms: 1782222222000, submitted_units: '100', reported_units: '40', limit_price: '0.106'}],
		orders: [{
			trade_id: 'T10', strategy_id: 'S10', source: 'manual', side: 'long', book: 'main', asset: 'DOGE',
			decision_id: null, state: 'acknowledged', claimed_ms: 1782222222000, confirmed_ms: 1782222222021,
			submitted_ms: 1782222222400, ack_ms: 1782222222432, refused_ms: null, units: '100', worst_price: '0.108',
			stop: '0.1', reserved_usd: '0.8', price_limit: '0.106', submitted_units: '100',
			reported_price: '0.10581', reported_units: '40'
		}]
	}}));
	await page.goto('/risk?scope=live&portfolio=exposure#portfolio');
	await expect(page.getByText('Margin by wallet')).toBeVisible();
	await expect(page.getByTestId('portfolio-exposure').getByText('$12.15')).toBeVisible();
	const history = page.getByTestId('order-history');
	await expect(page.getByTestId('portfolio-room')).toHaveText('Unknown');
	await history.getByText(/1 unresolved/).click();
	await history.getByText(/awaiting reconciliation/).click();
	await expect(history.getByText('40 units at $0.10581')).toBeVisible();
	await expect(history.getByText('100 units · Limit $0.106')).toBeVisible();
	await expect(history.getByRole('link')).toHaveCount(0);
	await expect(history.getByRole('button')).toHaveCount(0);
	await inspect(page, info, 'entry-history');
	await page.setViewportSize({ width: 360, height: 800 });
	await inspect(page, info, 'entry-history-mobile');
	expect(errors).toEqual([]);
	expect(writes).toEqual([]);
});

test('rehearses a rollback with protected and pending risk without activating a policy', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	await page.goto('/risk?scope=live&portfolio=rehearsal#portfolio');
	const simulation = page.getByRole('region', { name: 'Recovery rehearsal' });
	await simulation.getByRole('button', { name: 'Run recovery rehearsal' }).click();
	await expect(simulation.getByRole('status')).toContainText('40 of 100 units filled');
	const steps = simulation.getByRole('listitem');
	await expect(steps).toHaveCount(6);
	await expect(steps.nth(1)).toContainText('$0.32 open');
	const bars = await steps.nth(1).getByTestId('risk-bar').evaluate((bar) =>
		Array.from(bar.children, part => ({
			percent: Math.round(100 * part.getBoundingClientRect().width / bar.getBoundingClientRect().width),
			color: getComputedStyle(part).backgroundColor
		})));
	expect(bars.map(segment => segment.percent)).toEqual([32, 48]);
	expect(bars[0].color).not.toBe(bars[1].color);
	for (const segment of bars) expect(segment.color).not.toBe('rgba(0, 0, 0, 0)');
	await expect(steps.nth(3)).toContainText('Management only');
	await expect(steps.nth(3)).toContainText('Stop verified');
	await expect(steps.nth(3)).toContainText('$0.48 reserved');
	await expect(steps.nth(4)).toContainText('$0.00 reserved');
	await expect(steps.nth(5)).toContainText('$0.00 open');
	await expect(simulation).toContainText('remaining -4 units need fresh approval');
	await expect(simulation).toContainText('Economic result · Inconclusive');
	const outcomes = simulation.getByRole('table', {name: /Synthetic net after fees/});
	await expect(outcomes.getByRole('row').nth(1)).toContainText('-$0.0704');
	await expect(outcomes.getByRole('row').nth(2)).toContainText('-$0.5212');
	await inspect(page, info, 'rehearsal');
	await page.setViewportSize({ width: 350, height: 810 });
	await inspect(page, info, 'rehearsal-small');
	await page.route('**/api/portfolio/rehearsals', r => r.fulfill({status: 503, json: {}}));
	await simulation.getByRole('button', { name: 'Run again' }).click();
	await expect(simulation.getByRole('alert')).toBeVisible();
	await expect(steps).toHaveCount(0);
	expect(errors).toEqual([]);
	expect(writes).toEqual(['/api/portfolio/rehearsals', '/api/portfolio/rehearsals']);
});

test('links the selected UTC day and stressed fees to their own decisions', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	await page.goto(path);
	const panel = page.locator('#portfolio');
	await panel.getByRole('button', { name: 'Run synthetic example' }).click();
	const chart = panel.getByRole('region', { name: 'Cumulative replay results' });
	const date = chart.getByRole('slider');
	await expect(date).toHaveAttribute('max', '3', {timeout: 20000});
	await date.focus();
	await page.keyboard.press('Home');
	await expect(date).toHaveValue('0');
	await chart.getByRole('button', { name: /Higher fees/ }).click();
	await expect(chart).toContainText('Day change');
	const link = chart.getByRole('link', { name: /Inspect this day/ });
	await expect(link).toHaveAttribute('href', /constrained\.adverse&day=/);
	await page.setViewportSize({width: 360, height: 830});
	await inspect(page, info, 'history-small');
	if (process.env.FORVEN_E2E_CAPTURE === '1') await chart.screenshot({path:info.outputPath('chart.png')});
	await link.click();
	const feed = page.getByTestId('decision-feed');
	await expect(feed).toContainText('Higher fees');
	await expect(feed).toContainText('4 decisions');
	await feed.getByRole('link', { name: /A23 · short DOGE/ }).click();
	await expect(page.getByTestId('allocation-receipt')).toContainText('Execution events');
	await expect(page.getByTestId('simulated-execution')).toContainText('Partial fill · 80 of 125 units');
	const evidence = page.getByTestId('quote-evidence');
	await evidence.locator('summary').click();
	await expect(evidence.getByText('Decision', {exact:true})).toBeVisible();
	await expect(evidence.getByText('Best ask')).toHaveCount(3);
	await expect(evidence.getByText('Implementation shortfall')).toBeVisible();
	await inspect(page, info, 'quote-receipt');
	if (process.env.FORVEN_E2E_CAPTURE === '1') await evidence.screenshot({path:info.outputPath('quote-receipt.png')});
	await page.getByRole('link', { name: 'Close receipt' }).click();
	await feed.getByRole('link', { name: 'All days' }).click();
	await expect(feed).toContainText('16 decisions');
	expect(writes).toEqual(['/api/portfolio/replays']);
	expect(errors).toEqual([]);
});


test('records a future comparison without starting a job or accepting live policy data', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	const template = await (await page.request.get('/api/portfolio/trials/example')).json();
	await page.goto(path);
	const panel = page.getByTestId('portfolio-replay');
	await panel.getByText('Register a forward comparison', {exact:true}).click();
	const choose = async (content: unknown) => {
		await panel.getByLabel('Forward plan file').setInputFiles({
			name:'plan.json', mimeType:'application/json', buffer:Buffer.from(JSON.stringify(content))
		});
	};
	await choose({...template, policy:{...template.policy, scope:{...template.policy.scope,network:'mainnet'}}});
	await expect(panel.getByText(/Choose a simulation plan/)).toBeVisible();
	await choose(template);
	await expect(panel.getByText('210 scans · 5 comparisons')).toBeVisible();
	expect(writes).toEqual([]);
	await panel.getByRole('button',{name:'Register simulation plan'}).click();
	await expect(panel.getByText(/Plan saved/)).toBeVisible();
	await expect(panel.getByText('Awaiting data').first()).toBeVisible();
	await inspect(page, info, 'trial');
	await page.reload();
	await panel.getByText('Register a forward comparison',{exact:true}).click();
	await expect(panel.getByText('Awaiting data').first()).toBeVisible();
	await page.setViewportSize({width: 375, height: 812});
	await inspect(page, info, 'trial-mobile');
	expect(writes).toEqual(['/api/portfolio/trials']);
	expect(errors).toEqual([]);
});


test('shows execution coverage and price moves separately by side, wallet and phase', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	await page.route('**/api/portfolio/performance?*', async route => {
		const response = await route.fetch();
		const audit = await response.json();
		expect(audit.quality.entry.reports).toBe(0);
		const entry = { ...audit.quality.entry, reports: 8, fills: 6, partials: 1, unknown: 2,
			covered_usd: '450', filled_usd: '600', arrival_samples: 5, paired_samples: 3, response_samples: 6,
			fill_usd: '0.45', fill_bps: '10', delay_usd: '-0.09', delay_bps: '-3',
			p95_response_ms: '115.5', median_response_ms: '47', p95_protection_ms: '1250', protection_samples: 4 };
		const exit = { ...audit.quality.exit, reports: 1, unknown: 1 };
		const group = { phase: 'entry', asset: 'BTC', source: 'scanner', side: 'buy', wallet: 'c10cfee51471eac0' };
		await route.fulfill({ response, json: { ...audit, quality: { entry, exit, groups: [
			{ ...group, ...entry, reports: 6, unknown: 0 },
			{ ...group, ...exit, reports: 2, unknown: 2, asset: 'ETH', side: 'sell' }
		] } } });
	});
	await page.goto('/risk?scope=live&portfolio=performance#portfolio');
	const quality = page.getByTestId('order-quality');
	await expect(quality).toContainText('5 of 6 fills have valid arrival quotes');
	await expect(quality).toContainText('10.00 bps');
	await expect(quality).toContainText('-$0.09');
	await expect(quality).toContainText('1.25 s');
	await inspect(page, info, 'quality-wide');
	await page.setViewportSize({ width: 375, height: 820 });
	await quality.locator('summary').click();
	await inspect(page, info, 'quality-phone');
	await quality.getByLabel('Execution sample').selectOption('1');
	await expect(quality).toContainText('2 unknown');
	await expect(quality).not.toContainText('10.00 bps');
	await quality.getByRole('button', { name: 'Exits · 1' }).click();
	await expect(quality).toContainText('1 unknown');
	await expect(quality).not.toContainText('Stop verification');
	await expect(quality).not.toContainText('$0.00');
	expect(writes).toEqual([]);
	expect(errors).toEqual([]);
});


test('explains below-minimum signals and keeps the selected cause when opening a receipt', async ({ page }, info) => {
	const { errors, writes } = await prepare(page);
	const initial = await (await page.request.get('/api/portfolio/snapshot')).json();
	const now = Date.now();
	const scope = {...initial.scope, network: 'testnet', wallet: 'anonymous'};
	const row = {
		decision_id: 'test-size', intent_id: 'one', batch_id: 'scan', snapshot_id:'snapshot',
		strategy_id: 'S1', side: 'short', asset: 'NEAR', source: 'scanner', stage: 'probation',
		mode: 'observe', outcome: 'skipped', reasons: ['below_minimum'], as_of_ms: now, complete: true,
		full_units: '14', stage_units: '3.5', fitted_units: '3.5', minimum_units: '5',
		fitted_risk_usd: '0.63', minimum_risk_usd: '0.90', rounded_stop:'2.18', worst_price:'2',
		minimum_gap_units: '1.5', minimum_gap_usd: '0.27', lot_check: 'stage_short', stage_pct:'25'
	};
	await page.route('**/api/portfolio/snapshot', r => r.fulfill({ json: {
		...initial, scope, as_of_ms: now, latest: {batch_id: 'scan', as_of_ms: now, complete: true, received: 3, expected: 3, counts:{ skipped: 1, held: 2 }}
	}}));
	await page.route('**/api/portfolio/decisions**', r => {
		const url = new URL(r.request().url());
		const base = {scope_id: initial.scope_id, run_id: 'scanner', mode: 'observe', as_of_ms: now };
		if (url.pathname.endsWith('/test-size')) return r.fulfill({ json: {
			...base, decision: row, complete:true, snapshot:{scope}, events: [], competitors: []
		}});
		const filtered = url.searchParams.get('lot_check') === 'stage_short';
		return r.fulfill({json:{
			...base, items: [row], counts: filtered ? {skipped:1} : {skipped:1, held:2}, total: filtered ? 1 : 3,
			lot_checks: filtered ? {stage_short:1} : {stage_short:1, fits:1, unchecked:1},
			incomplete_observations: filtered ? 0 : 1, reasons:{below_minimum:1}, next_cursor:null
		}});
	});
	const [decisions] = await Promise.all([
		page.waitForResponse(response => {
			const url = new URL(response.url());
			return url.pathname === '/api/portfolio/decisions'
				&& url.searchParams.get('mode') === 'observe'
				&& url.searchParams.get('scope_id') === initial.scope_id;
		}, { timeout: 15_000 }),
		page.goto('/risk?scope=live&portfolio=decisions#portfolio')
	]);
	expect(decisions.ok()).toBe(true);
	const checks = page.getByRole('region', {name:'Order minimum checks'});
	await expect(checks).toContainText('1 of 2 measured requests');
	await expect(checks).toContainText('No size evidence');
	await inspect(page, info, 'lot-checks');
	await checks.getByRole('link', {name: /Stage allowance too small/}).click();
	await expect(checks).toContainText('1 of 1 measured request');
	await expect(page).toHaveURL(/lot_check=stage_short/);
	await page.setViewportSize({width: 350, height: 810});
	await page.getByRole('link', {name: /S1 · short NEAR/}).click();
	const gap = page.getByTestId('size-gap');
	await expect(gap).toContainText('3.5 units fit');
	await expect(gap).toContainText('1.5 units, or $0.27');
	await expect(page.getByTestId('allocation-receipt').getByText('No order', {exact:true})).toHaveCount(3);
	await inspect(page, info, 'lot-decision-phone');
	await page.getByRole('link', {name: 'Close receipt'}).click();
	await checks.getByRole('link', {name:/Clear size filter/}).click();
	await expect(checks).toContainText('1 of 2 measured requests');
	await inspect(page, info, 'lot-checks-phone');
	expect(errors).toEqual([]);
	expect(writes).toEqual([]);
});


test('traces a simulated cooldown to the close that started it without submitting an order', async ({ page }, info) => {
	test.setTimeout(60_000);
	const { errors, writes } = await prepare(page);
	const tape = await (await page.request.get('/api/portfolio/replays/example')).json();
	const profile = tape.profiles.find((p: { strategy_id: string }) => p.strategy_id === 'A23');
	profile.position_rules.cooldown_ms = 86_400_000;
	await page.goto(path);
	const panel = page.getByTestId('portfolio-replay');
	await panel.getByText('Import a local simulation', { exact: true }).click();
	await panel.getByLabel('Simulation file').setInputFiles({
		name: 'cooldown.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(tape))
	});
	await panel.getByRole('button', { name: 'Run selected file' }).click();
	await expect(panel.getByText(/16 raw triggers · 14 entry signals · 2 suppressed before sizing/)).toBeVisible({ timeout: 30_000 });
	await panel.getByRole('link', { name: 'Waiting after an exit · 2' }).click();
	const feed = page.getByTestId('decision-feed');
	const rows = feed.getByRole('link', { name: /A23 · short DOGE/ });
	await expect(rows).toHaveCount(2);
	await rows.first().click();
	const receipt = page.getByTestId('allocation-receipt');
	await expect(receipt).toContainText('Only a fresh signal at or after the cooldown can be sized');
	const events = receipt.getByText('Execution events', { exact: true });
	const deadline = receipt.getByText(/Cooldown ends/);
	await expect(deadline).toBeVisible();
	await events.press('Enter');
	await expect(deadline).toBeHidden();
	await events.press('Enter');
	await expect(deadline).toBeVisible();
	await expect(receipt.getByText(/· Closed /)).toBeVisible();
	await page.setViewportSize({ width: 375, height: 812 });
	await inspect(page, info, 'cooldown-decision-mobile');
	expect(writes).toEqual(['/api/portfolio/replays']);
	expect(errors).toEqual([]);
});

