import { expect, test, type Page, type TestInfo } from 'playwright/test';
import { snapshot } from '../src/tests/pilotFixture';

async function setup(page: Page) {
	const errors: string[] = [];
	let expired = false;
	page.on('pageerror', e => errors.push(e.message));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	const settings = await page.request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at:'2026-01-01T00:00:00Z' };
	await page.route('**/*', async route => {
		const url = new URL(route.request().url());
		if (url.hostname !== '127.0.0.1' || !['4173','8017'].includes(url.port)) return route.abort();
		if (url.pathname.startsWith('/api/') && !['GET','OPTIONS','HEAD'].includes(route.request().method())) {
			errors.push(url.pathname);
			return route.abort();
		}
		if (url.pathname==='/api/settings') return route.fulfill({json});
		if (url.pathname==='/api/portfolio/pool/status') {
			const r = snapshot(Date.now());
			if (expired) Object.assign(r,{current:null,valid_ms:0,verified:false,reason:'display_expired'});
			return route.fulfill({json:r});
		}
		return route.continue();
	});
	return {errors,expire(){expired=true;}};
}

async function inspect(page:Page,info:TestInfo,name:string) {
	const box=page.getByTestId('pilot-monitor');
	await expect(box.getByText('BTC · Exchange net Flat')).toBeVisible();
	const overflow=await box.evaluate(n=>Math.max(n.scrollWidth-n.clientWidth,n.getBoundingClientRect().right-window.innerWidth));
	expect(overflow,name).toBeLessThanOrEqual(1);
	if (process.env.FORVEN_E2E_CAPTURE!=='1') return;
	const original=page.viewportSize()!;
	try {
		await page.setViewportSize({...original,height:await box.evaluate(n=>n.scrollHeight+330)});
		await box.screenshot({path:info.outputPath(name+'.png'),animations:'disabled'});
	} finally { await page.setViewportSize(original); }
}

test('shared capital shows both legs, decision costs and expiry without sending commands',async({page},info)=>{
	const state=await setup(page);
	await page.setViewportSize({width:1440,height:940});
	await page.goto('/live-trades');
	const box=page.getByTestId('pilot-monitor');
	await expect(box.getByText('Testnet · test funds')).toBeVisible({timeout:15000});
	await expect(box.getByText(/If all shorts exit first, it becomes Long/)).toBeVisible();
	await expect(box.getByText(/skip the reduced trial/)).toBeVisible();
	await expect(box.getByText('Exchange fill · BTC')).toHaveCount(2);
	await expect(box.getByText(/Minimum entry/)).toBeVisible();
	await box.getByText('Strategy breakdown').click();
	await expect(box.getByText('S02118 · Funding −$0.0015')).toBeVisible();
	await expect(box.getByText('S20481 · Funding $0.0015')).toBeVisible();
	await inspect(page,info,'pilot-desktop');
	await box.getByLabel('Find strategy').fill('s32100');
	await expect(box.getByText('Tested leverage',{exact:false})).toHaveCount(0);
	await box.getByLabel('Find strategy').clear();
	await box.getByLabel('Position filter').selectOption('open');
	await expect(box.getByText(/skip the reduced trial/)).toHaveCount(0);
	await box.getByRole('link',{name:/Review portfolio risk/}).click();
	await expect(page).toHaveURL(/risk\?scope=live&portfolio=pool/);
	await expect(box.getByText('BTC · Exchange net Flat')).toBeVisible();
	await expect(box.getByRole('link',{name:/Review shared-pool replays/})).toHaveAttribute('href','/pipeline#live-engine-review');
	await expect(page.getByTestId('pool-sandbox')).toHaveCount(0);
	await page.setViewportSize({width:360,height:780});
	await inspect(page,info,'pilot-mobile');
	await page.setViewportSize({width:320,height:640});
	await inspect(page,info,'pilot-small');
	await box.getByRole('link',{name:/Live trades/}).click();
	await expect(page).toHaveURL(/live-trades/);
	await expect(box.getByText('BTC · Exchange net Flat')).toBeVisible();
	state.expire();
	await expect(box.getByText(/signed account report expired/)).toBeVisible();
	await expect(box.getByText(/Exchange net/)).toHaveCount(0);
	await expect(box.getByText(/does not mean the account is flat/)).toBeVisible();
	expect(state.errors).toEqual([]);
});

test('the shared desk opens the live engine review and its cleared deep link without a write', async ({page}) => {
	const state = await setup(page);
	await page.route('**/api/live/netting/engine-review', route => {
		expect(route.request().method()).toBe('GET');
		return route.fulfill({ json: { engine_version:16, network:null, review_id:null, hold:null, items:[] } });
	});
	await page.goto('/live-trades');
	await page.getByTestId('pilot-monitor').getByRole('link', { name:/Review shared-pool replays/ }).click();
	await expect(page).toHaveURL(/\/pipeline#live-engine-review$/);
	const review = page.locator('#live-engine-review');
	await expect(review).toContainText('No shared-pool engine replays');
	await expect(review).toBeInViewport();
	await page.reload();
	await expect(review).toContainText('No shared-pool engine replays');
	await expect(review).toBeInViewport();
	expect(state.errors).toEqual([]);
});

test('an unverified execution mode cannot fall through to a legacy trading control',async({page})=>{
	const state=await setup(page);
	await page.route('**/api/portfolio/pool/status', route=>route.fulfill({status:503,json:{detail:'Unavailable'}}));
	await page.goto('/live-trades?select=S02118');
	const box=page.getByTestId('pilot-monitor');
	await expect(box.getByText(/Current status could not be verified/)).toBeVisible();
	await expect(page.getByTestId('desk-rail-item')).toHaveCount(0);
	await expect(page.getByText('Execution status unknown')).toBeVisible();
	await expect(page.getByTestId('emergency-halt-btn')).toBeEnabled();
	expect(state.errors).toEqual([]);
});

test('pool emergency submission reports the request and never claims flat',async({page})=>{
	const state=await setup(page);
	let submits=0;
	await page.route(/\/api\/(?:forven\/)?emergency-halt$/, async r=>{
		submits++;
		expect(r.request().postDataJSON()).toEqual({confirm:true});
		await r.fulfill({json:{execution_owner:'pool',ok:false,system_paused:true,request_stored:true,
			closed:[],open_live_rows:null,unconfirmed_count:1,requires_reconciliation:true}});
	});
	await page.goto('/live-trades');
	await expect(page.getByText('BTC · Exchange net Flat')).toBeVisible();
	await page.getByTestId('emergency-halt-btn').click();
	const dialog=page.getByRole('dialog',{name:/emergency halt/i});
	await expect(dialog).toContainText('Opposing strategies can remain open');
	await dialog.getByRole('button',{name:'Pause and request exits'}).click();
	await expect(dialog.getByRole('alert')).toContainText(/request was recorded.*exits remain unconfirmed/);
	await expect(dialog.getByRole('button',{name:'Pause and request exits'})).toHaveCount(0);
	expect(submits).toBe(1);
	expect(state.errors).toEqual([]);
});
