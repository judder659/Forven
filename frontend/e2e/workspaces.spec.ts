import { expect, test, type Page } from 'playwright/test';
import { fixtureBars, fixtureGaps, fixtureRows, fixtureSeriesDetail } from '../src/lib/api/dataManagerFixtures';

test.beforeEach(async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', route => route.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
});

test.afterEach(async ({ page }) => page.unrouteAll({ behavior: 'wait' }));

const pages = [
	['/pipeline?tab=pipeline', 'operations'],
	['/diagnostics', 'diagnostics'],
	['/settings', 'settings-page'],
	['/integrations', 'integrations'],
	['/integrations/mcp', 'tool-servers'],
	['/risk?scope=paper', 'risk-page'],
	['/data/get', 'data-get'],
	['/data/setup', 'data-setup'],
	['/data/import', 'data-import'],
	['/lab', 'forge'],
	['/bot-factory', 'bot-factory'],
	['/bot-factory/editor', 'bot-editor'],
	['/bot-factory/arena', 'bot-arena'],
	['/agents/toolsets', 'agent-toolsets'],
	['/paper-trades', 'trading-desk-paper'],
	['/live-trades', 'trading-desk-live'],
	['/all-trades', 'all-trades'],
	['/pnl-calendar', 'pnl-calendar-page'],
];

async function checkWidth(page: Page, id: string, width: number) {
	await page.setViewportSize({ width, height: width > 1000 ? 960 : 844 });
	const root = page.getByTestId(id);
	await expect(root).toBeVisible();
	await expect.poll(() => root.evaluate(el => Math.max(
		el.scrollWidth - el.clientWidth,
		el.getBoundingClientRect().right - window.innerWidth
	)), { message: id + ' at ' + width }).toBeLessThanOrEqual(1);
}

for (const [path, id] of pages) {
	test(id + ' fits desktop, tablet and phone widths', async ({ page }) => {
		const errors: string[] = [];
		page.on('pageerror', error => errors.push(error.message));
		await page.goto(path);
		const root = page.getByTestId(id);
		for (const width of [1440, 768, 320]) await checkWidth(page, id, width);
		if (id === 'operations') {
			await root.getByRole('button', { name: 'Code Review' }).click();
			await root.getByLabel('Search code suggestions').fill('strategy');
			await checkWidth(page, id, 320);
		} else if (id === 'data-get') {
			await root.getByRole('button', { name: /^A market/ }).click();
			await expect(root.getByRole('heading', { name: 'Market', exact: true })).toBeVisible();
			await checkWidth(page, id, 320);
		} else if (id === 'integrations') {
			await root.getByRole('link', { name: 'Agent Tool Servers' }).click();
			await expect(page.getByTestId('tool-servers')).toBeVisible();
		} else if (id === 'diagnostics') {
			await root.getByLabel('Filter health checks').selectOption('fail');
			await expect(root.getByLabel('Filter health checks')).toHaveValue('fail');
		} else if (id === 'pnl-calendar-page') {
			const gross = root.getByRole('button', { name: 'Gross', exact: true });
			await gross.click();
			const list = root.getByRole('button', { name: 'Daily list' });
			await list.click();
			await expect(list).toHaveAttribute('aria-pressed', 'true');
			await expect(gross).toHaveAttribute('aria-pressed', 'true');
			await checkWidth(page, id, 320);
		} else if (id === 'risk-page') {
			await expect(root.getByRole('link', { name: /Paper desk/ })).toHaveAttribute('href', '/paper-trades');
		}
		expect(errors).toEqual([]);
	});
}

test('a stored series keeps quality and row details accessible', async ({ page }) => {
	const ref = { symbol: 'BTC-USDT', timeframe: '1h' };
	const api = '**/api/data/series/BTC-USDT/1h';
	await page.route(api + '?*', route => route.fulfill({ json: fixtureSeriesDetail(ref) }));
	await page.route(api + '/bars?*', route => route.fulfill({ json: fixtureBars(ref) }));
	await page.route(api + '/rows?*', route => route.fulfill({ json: fixtureRows(ref) }));
	await page.route(api + '/gaps?*', route => route.fulfill({ json: fixtureGaps(ref) }));
	await page.goto('/data/series/BTC-USDT/1h');
	await expect(page.getByRole('heading', { name: 'Freshness & quality' })).toBeVisible();
	await expect(page.getByRole('heading', { name: 'Stored rows' })).toBeVisible();
	for (const width of [1440, 768, 320]) await checkWidth(page, 'data-series', width);
});

test('server and tool searches preserve explicit tool discovery', async ({ page }) => {
	const server = {
		name: 'example', enabled: false, transport: 'http', args: [], headers: {}, env: {},
		tools_include: null, tools_exclude: [], url_configured: true
	};
	let checks = 0;
	await page.route('**/api/mcp/servers', route => route.fulfill({ json: { servers: [server] } }));
	await page.route('**/api/mcp/servers/example', route => route.fulfill({ json: server }));
	await page.route('**/api/mcp/servers/example/tools', route => {
		checks++;
		return route.fulfill({ json: { tools: [{ name: 'report' }, { name: 'lookup' }] } });
	});
	await page.goto('/integrations/mcp');
	const search = page.getByLabel('Filter servers');
	await search.fill('missing');
	await expect(page.getByText('No matching servers.')).toBeVisible();
	await search.fill('EXAMPLE');
	await page.getByRole('link', { name: 'example', exact: true }).click();
	const detail = page.getByTestId('tool-server-detail');
	await expect(detail.getByText('Configuration', { exact: true })).toBeVisible();
	expect(checks).toBe(0);
	const discover = detail.getByRole('button', { name: 'Check tools' });
	page.once('dialog', dialog => dialog.dismiss());
	await discover.click();
	expect(checks).toBe(0);
	page.once('dialog', dialog => dialog.accept());
	await discover.click();
	await detail.getByLabel('Filter tools').fill('rep');
	await expect(detail.getByText('report', { exact: true })).toBeVisible();
	await expect(detail.getByText('lookup', { exact: true })).toHaveCount(0);
	await checkWidth(page, 'tool-server-detail', 320);
	expect(checks).toBe(1);
});

test('a job moving between polls counts once and completion filters keep failures inspectable', async ({ page }) => {
	await page.route('**/api/jobs?*', route => {
		const status = new URL(route.request().url()).searchParams.get('status');
		const active = status === 'queued' || status === 'running';
		return route.fulfill({ json: [{
			id: active ? 'moving-job' : 'job-' + status, type: 'backtest', status,
			updated_at: '2026-01-01T00:00:00Z', error: status === 'failed' ? 'Data unavailable' : null
		}] });
	});
	await page.goto('/pipeline?tab=pipeline');
	const root = page.getByTestId('operations');
	await expect(root.getByText('1 active or queued')).toBeVisible();
	const job = root.getByRole('link').filter({ hasText: 'moving-job' });
	await expect(job).toHaveCount(1);
	await expect(job).toContainText('running');
	await root.getByLabel('Filter recent jobs').selectOption('failed');
	await expect(root.getByText('job-succeeded')).toHaveCount(0);
	await root.getByText('Error details').click();
	await expect(root.getByText('Data unavailable', { exact: true })).toBeVisible();
});
