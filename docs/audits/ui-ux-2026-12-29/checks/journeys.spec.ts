import {test, expect} from 'playwright/test';
import {prepare, record} from './helpers';

test('08 · single critical reason at phone width', async ({page}) => {
	await prepare(page);
	await page.setViewportSize({width:390,height:844});
	const message = 'Scheduler heartbeat stale';
	await page.route('**/api/health/alerts?*', route => route.fulfill({json:{count:1,alerts:[
		{component:'scheduler',message,severity:'critical',timestamp:new Date().toISOString()},
	]}}));
	await page.goto('/');
	const banner = page.getByTestId('critical-alerts-banner');
	await expect(banner).toContainText(message);
	const reason = banner.getByText(message,{exact:false}).last();
	const widths = await reason.evaluate(node => [node.clientWidth,node.scrollWidth]);
	const expandable = await banner.getByRole('button',{name:/more|details|expand/i}).count();
	await record('08', 'Alert width / text ' + widths.join('/') + ' px, expand controls ' + expandable,
		widths[1] > widths[0] && !expandable, page);
});

test('09 · failed setup completion reports inside wizard', async ({page}) => {
	await prepare(page,false);
	await page.goto('/');
	await page.getByText(/Skip setup —/).click();
	const confirm = page.getByTestId('wizard-skip-confirm-yes');
	const failed = page.waitForResponse(r => r.url().endsWith('/api/settings/ui') && r.status() === 503);
	await confirm.click();
	await failed;
	await expect(confirm).toBeEnabled();
	const error = await page.getByRole('dialog').getByText(/could not save|failed|try again/i).count();
	await record('09','Inline error messages after simulated setup 503 = ' + error, error === 0, page);
});

test('12 · retry after dismissal keeps the original submission identity', async ({page}) => {
	await prepare(page);
	const ids: string[] = [];
	await page.route('**/api/ideas',route => {
		if (route.request().method() !== 'POST') return route.fallback();
		ids.push(route.request().postDataJSON().submission_id);
		return route.fulfill({status:503,json:{detail:'Reply interrupted'}});
	});
	await page.goto('/lab');
	const open = page.getByRole('button',{name:'+ Submit idea'});
	const dialog = page.getByRole('dialog',{name:'Submit an idea'});
	const draft = dialog.getByPlaceholder('What the market does',{exact:false});
	const text = 'Compare a synthetic range with the preceding session.';
	const send = dialog.getByRole('button',{name:'Submit idea',exact:true});
	await open.click();
	await draft.fill(text);
	await send.click();
	await expect(dialog.getByRole('alert')).toBeVisible();
	await dialog.getByRole('button', {name:'Close',exact:true}).click();
	await expect(dialog).toBeHidden();
	await open.click();
	const restored = await draft.inputValue() === text;
	if (!restored) await draft.fill(text);
	await dialog.getByRole('button',{name:/^(Retry same submission|Submit idea)$/}).click();
	await expect.poll(() => ids.length).toBe(2);
	expect(ids.every(Boolean)).toBeTruthy();
	await record('12','Restored draft = ' + restored + ', distinct submission IDs = ' + new Set(ids).size,
		ids[0] !== ids[1], page);
});

test('13 · empty trade history offers a visible next step', async ({page}) => {
	await prepare(page);
	await page.setViewportSize({width:390,height:844});
	await page.goto('/all-trades');
	const link = page.getByRole('link',{name:'Open Paper Trades',exact:true});
	await expect(link).toBeVisible();
	const right = await link.evaluate(node => Math.round(node.getBoundingClientRect().right));
	await record('13','Paper link right edge ' + right + ' px on a 390 px screen',right > 390,page);
});
