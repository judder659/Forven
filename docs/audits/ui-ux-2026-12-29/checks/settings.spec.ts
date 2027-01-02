import { test, expect, type Page } from 'playwright/test';
import { prepare, record } from './helpers';

test.beforeEach(async ({page}) => { await prepare(page); });

async function openResearch(page: Page) {
	const settings = await (await page.request.get('/api/settings')).json();
	expect(settings.trading_mode).toBe('paper');
	const research = {...settings.research_settings, candidate_min_feed_coverage_pct: 50, auto_search_grid: true};
	const writes: Record<string, unknown>[] = [];
	await page.route('**/api/settings', route => route.fulfill({json: {
		...settings, setup_wizard_completed_at: '2026-01-01', research_settings: research
	}}));
	await page.route('**/api/settings/research', route => {
		if (route.request().method() !== 'PUT') return route.fallback();
		const patch = route.request().postDataJSON().research_settings;
		writes.push(patch);
		Object.assign(research, patch);
		return route.fulfill({json: {status: 'ok'}});
	});
	await page.goto('/settings#backtesting');
	const coverage = page.getByTestId('research-min-feed-coverage-pct');
	await expect(coverage).toHaveValue('50');
	return {coverage, writes};
}

test('21a · Save all and return to Research', async ({page}) => {
	const {coverage, writes} = await openResearch(page);
	const grid = page.locator('input[id="research.auto_search_grid"]');
	await expect(grid).toBeChecked();
	await coverage.fill('70');
	await expect(coverage).toHaveValue('70');
	await grid.uncheck();
	const save = page.getByRole('button', {name: 'Save all', exact: true});
	await expect(save).toBeEnabled();
	await save.click();
	await expect(page.getByRole('button', {name: 'Revert all', exact: true})).toBeHidden();
	expect(writes.some(p => p.auto_search_grid === false)).toBe(true);
	await page.locator('button[data-area="home"]').click();
	const guarded = await page.getByRole('dialog', {name: /Discard unsaved/}).isVisible();
	if (!guarded) {
		await expect(coverage).toBeHidden();
		await page.locator('button[data-area="backtesting"]').click();
		await expect(grid).not.toBeChecked();
		await coverage.scrollIntoViewIfNeeded();
	}
	const value = await coverage.inputValue();
	const saved = writes.some(p => p.candidate_min_feed_coverage_pct === 70);
	await record('21a', `Save all sent grid off. Coverage edited from 50 to 70, submitted = ${saved}, leave prompt = ${guarded}, displayed = ${value}.`,
		!guarded && !saved && value === '50', page);
});

test('21b · Clear minimum feed coverage and save Research', async ({page}) => {
	const {coverage, writes} = await openResearch(page);
	const save = page.getByTestId('research-save');
	await expect(save).toBeEnabled();
	await coverage.fill('');
	const displayed = await coverage.inputValue();
	if (await save.isEnabled()) {
		await save.click();
		await expect.poll(() => writes.length).toBeGreaterThan(0);
	}
	await coverage.scrollIntoViewIfNeeded();
	const submitted = writes[0]?.candidate_min_feed_coverage_pct;
	await record('21b', `Cleared 50. Displayed ${displayed || 'blank'}, submitted ${submitted ?? 'no value'} (0 disables the check).`,
		submitted === 0, page);
});

test('21c · Diagnostics inbox read fails', async ({page}) => {
	await page.route(url => url.pathname === '/api/notifications' && url.searchParams.get('actionable') === 'true',
		route => route.fulfill({status: 503, json: {detail: 'Audit inbox unavailable'}}));
	await page.goto('/diagnostics');
	await expect(page.getByRole('button', {name: 'Inbox', exact: true})).toBeVisible();
	const error = page.getByText(/Audit inbox unavailable/).first();
	await expect(error).toBeVisible();
	await error.scrollIntoViewIfNeeded();
	const empty = await page.getByText(/No actionable notifications/).isVisible();
	await record('21c', `Inbox returned 503. Error visible alongside “No actionable notifications” = ${empty}.`, empty, page);
});

test('21d · the local save preserves a pending grid change and the global save preserves coverage', async ({page}) => {
	const {coverage, writes} = await openResearch(page);
	const grid = page.locator('input[id="research.auto_search_grid"]');
	await grid.uncheck();
	await coverage.fill('70');
	await page.getByTestId('research-save').click();
	await expect(page.getByText('Research settings saved.', {exact:true})).toBeVisible();
	await expect(grid).not.toBeChecked();
	await page.getByRole('button',{name:'Save all',exact:true}).click();
	await expect(page.getByRole('button',{name:'Revert all',exact:true})).toBeHidden();
	await page.locator('button[data-area="home"]').click();
	await expect(coverage).toBeHidden();
	await page.locator('button[data-area="backtesting"]').click();
	await expect(coverage).toHaveValue('70');
	await expect(grid).not.toBeChecked();
	await record('21d', JSON.stringify(writes), writes.length !== 2 ||
		writes[0].candidate_min_feed_coverage_pct !== 70 || 'auto_search_grid' in writes[0] || writes[1].auto_search_grid !== false);
});
