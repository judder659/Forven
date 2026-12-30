import { test, expect } from 'playwright/test';
import { prepare, record } from './helpers';
import { fixtureEstimate, fixtureIdentityResolve, fixtureImportPreview, fixtureTargets } from '../src/lib/api/dataManagerFixtures';
import type { DownloadRequestItem } from '../src/lib/api/dataManagerTypes';

test('18a · Import after a failed time zone recheck', async ({ page }) => {
	await prepare(page);
	const preview = fixtureImportPreview('sample.csv', { symbol: 'XAU-USD', timeframe: '1h' });
	const csv = [preview.columns, ...preview.sample.map(row => preview.columns.map(key => row[key]))]
		.map(row => row.join(',')).join('\n');
	let failCheck = false;
	await page.route('**/api/data/acquire/import/preview', route => route.fulfill(failCheck
		? { status: 503, json: { detail: 'Time zone recheck unavailable' } }
		: { json: preview }));

	await page.goto('/data/import');
	await page.locator('input[type=file][accept*="csv"]').setInputFiles({
		name: preview.filename, mimeType: 'text/csv', buffer: Buffer.from(csv),
	});
	await page.getByPlaceholder('e.g. XAU-USD').fill('XAU-USD');
	const submit = page.getByRole('button', { name: 'Import', exact: true });
	const zone = page.getByLabel('Time zone of naive times');
	await expect(zone).toHaveValue('UTC');
	await expect(submit).toBeEnabled();
	failCheck = true;
	await zone.selectOption('America/New_York');
	await expect(page.getByText(/Refresh failed.*Time zone recheck unavailable|Could not load the file check/i)).toBeVisible();
	await expect(zone).toHaveValue('America/New_York');
	const enabled = await submit.isVisible() && await submit.isEnabled();
	if (await submit.isVisible()) await submit.scrollIntoViewIfNeeded();
	await record('18a', `UTC preview succeeded, New York preview returned 503, Import enabled = ${enabled}`, enabled, page);
});

test('18b · Compare the reviewed download count to the intercepted payload', async ({ page }) => {
	await prepare(page);
	const symbol = 'BTC-USDT';
	const conflict = '4h has a different stored source';
	await page.route('**/api/data/identity/resolve?*', route => route.fulfill({ json: fixtureIdentityResolve(symbol) }));
	await page.route('**/api/data/acquire/targets?*', route => route.fulfill({ json: fixtureTargets(symbol) }));
	await page.route('**/api/data/acquire/estimate', route => {
		const estimate = fixtureEstimate(route.request().postDataJSON().items);
		for (const row of estimate.estimates) if (row.item.timeframe === '4h') row.blocked = conflict;
		return route.fulfill({ json: estimate });
	});
	// Capture the proposed batch locally. No download or job is created.
	await page.route('**/api/data/acquire/downloads', route =>
		route.fulfill({ status: 422, json: { detail: 'Audit intercepted the batch' } }));
	await page.goto('/data/get?symbol=BTC-USDT&timeframe=1h&history=all');
	const choices = page.getByRole('group', { name: 'Timeframes' });
	await expect(choices.getByRole('button', { name: /^1h/ })).toHaveAttribute('aria-pressed', 'true');
	await choices.getByRole('button', { name: /^4h/ }).click();
	await expect(page.getByText(conflict, { exact: true })).toBeVisible();
	const review = page.getByRole('button', { name: /^Review/ });
	let label = 'Review disabled';
	let submitted: string[] = [];
	if (await review.isEnabled()) {
		await review.click();
		const start = page.getByRole('button', { name: /^Start \d+ download/ });
		label = (await start.innerText()).trim();
		if (await start.isEnabled()) {
			const request = page.waitForRequest('**/api/data/acquire/downloads');
			await start.click();
			submitted = (await request).postDataJSON().items.map((item: DownloadRequestItem) => item.timeframe);
		}
	}
	await record('18b', `4h blocked, “${label}”, intercepted [${submitted.join(', ')}]`, submitted.includes('4h'), page);
});

test('11a · missing four-hour venue series retains its scope through review', async ({page}) => {
	await prepare(page);
	const symbol = 'BTC-USDT';
	await page.route('**/api/data/series/BTC-USDT/4h?*', route => route.fulfill({status:404, json:{detail:'No stored series'}}));
	await page.route('**/api/data/identity/resolve?*', route => route.fulfill({json:fixtureIdentityResolve(symbol)}));
	await page.route('**/api/data/acquire/targets?*', route => route.fulfill({json:fixtureTargets(symbol)}));
	const estimates: DownloadRequestItem[][] = [];
	await page.route('**/api/data/acquire/estimate', route => {
		const items = route.request().postDataJSON().items;
		estimates.push(items);
		return route.fulfill({json:fixtureEstimate(items)});
	});
	await page.goto('/data/series/BTC-USDT/4h?venue=okx%3Aperp');
	await page.getByRole('link',{name:'Get this data'}).click();
	await page.getByRole('button',{name:/^Review/}).click();
	await expect(page.getByRole('button',{name:/^Start 1 download/})).toBeVisible();
	const items = estimates.at(-1)!;
	await record('11a', JSON.stringify(items), items.length !== 1 || items[0].venue !== 'okx:perp' ||
		items[0].timeframe !== '4h' || items[0].symbol !== symbol || Boolean(items[0].streams?.length), page);
});
