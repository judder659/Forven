import { test, expect } from 'playwright/test';

test.afterEach(async ({page}) => { await page.unrouteAll({behavior: "wait"}); });
test.beforeEach(async ({page, request}) => {
	const response = await request.get('/api/settings');
	expect(response.ok()).toBeTruthy();
	const json = {...await response.json(), setup_wizard_completed_at:'2026-01-01T00:00:00Z'};
	await page.route('**/api/settings', route => route.fulfill({json}));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack','1'));
});

test('desk never manufactures clearance or a network on outage', async ({page}) => {
	await page.route(/\/api\/(dashboard|risk|system\/heartbeat)(?:\?.*)?$/, r => r.fulfill({status:503,json:{detail:'offline'}}));
	await page.goto('/live-trades');
	const status=page.getByTestId('desk-status');
	await expect(status).toBeVisible();
	await expect(status).not.toContainText(/7 of 7|mainnet|trading allowed/i);
	await expect(status).toContainText(/unknown|unavailable/i);
	await expect(page.getByText(/Daily loss limit 5%/)).toHaveCount(0);
});

for (const mode of ['paper','live']) {
	test(mode+' desk never substitutes the first row for a missing selection',async ({page})=>{
		await page.route('**/api/paper/sessions*', r=>r.fulfill({json:[{
			id:'compat:strategy:S00002:1',strategy_id:'S00002',strategy_name:'Example B',symbol:'BTC/USDT',
			timeframe:'1h',initial_capital:10000,capital:10000,leverage:1,status:'active',params:{},trades:[],positions:[],open_positions:[]
		}]}));
		await page.goto('/'+mode+'-trades?select=S00001');
		await expect(page.getByTestId('desk-target-unavailable')).toContainText('S00001');
		await expect(page.getByTestId('desk-ticket-review')).toHaveCount(0);
		await expect(page).toHaveURL(/select=S00001/);
		await page.goto('/'+mode+'-trades?select=S00002');
		await page.getByText('Preview manual entry', { exact: true }).click();
		await expect(page.getByTestId('desk-ticket-review')).toBeVisible();
		await expect(page.getByTestId('desk-target-unavailable')).toHaveCount(0);
	});
}
test('desk identifies testnet as simulated',async({page})=>{
	await page.goto('/live-trades');
	await expect(page.getByTestId('desk-status')).toContainText(/testnet/i);
	await expect(page.locator('main header').filter({hasText:/trades/i}).first()).toContainText(/simulated|play money/i);
	await expect(page.getByText(/Orders placed here are real/)).toHaveCount(0);
});

test('processes distinguish outages from an empty queue and recover', async ({page}) => {
	let down = true;
	await page.route(/\/api\/jobs\?/, r => r.fulfill(down ? {status:503,json:{detail:'offline'}} : {json:[]}));
	await page.goto('/pipeline?tab=pipeline');
	await expect(page.getByText(/Unavailable: active processes/)).toBeVisible();
	await expect(page.getByText('No recent job completions.')).toHaveCount(0);
	down = false;
	await page.getByRole('button',{name:'Retry',exact:true}).click();
	await expect(page.getByText('No recent job completions.')).toBeVisible();
});

test('home labels a partial refresh and recovers without a reload', async ({page})=>{
	await page.route('**/api/risk', r=>r.fulfill({status:503,json:{detail:'offline'}}));
	await page.goto('/');
	await expect(page.getByText(/Unavailable: .*risk/)).toBeVisible();
	await expect(page.getByText(/Nothing needs you/)).toHaveCount(0);
	await page.unroute('**/api/risk');
	await page.getByRole('button',{name:'Retry',exact:true}).click();
	await expect(page.getByText(/Unavailable: .*risk/)).toHaveCount(0);
});

for (const [path,input] of [['/strategy-creator','input[aria-label="strategy name"]'],['/bot-factory/editor','#name']]) {
	test(path+' guards unsaved drafts', async ({page}) => {
		await page.goto(path);
		await page.locator(input).fill('My test draft');
		const away = page.locator('aside a[href="/data"]').first();
		await away.click();
		const dialog = page.getByRole('dialog',{name:'Unsaved changes'});
		await expect(dialog).toBeVisible();
		await dialog.getByRole('button',{name:'Stay',exact:true}).click();
		await expect(page.locator(input)).toHaveValue('My test draft');
		await away.click();
		await dialog.getByText('Discard changes').click();
		await expect(page).toHaveURL(/\/data$/);
	});
}

test('the data repair path restores the manual test and rechecks readiness', async ({page})=>{
	await page.goto('/backtest/new');
	const strategy = page.locator('#bt-strategy');
	await expect(strategy.locator('option').nth(1)).toBeAttached();
	await strategy.selectOption({index:1});
	const key = await strategy.inputValue();
	await page.getByTestId('readiness-chip').click();
	await page.getByTestId('readiness-panel').locator('a').first().click();
	await expect(page).toHaveURL(/\/data\/get/);
	await page.getByRole('link',{name:/Return to backtest/}).click();
	await expect(strategy).toHaveValue(key);
	await expect(page.getByTestId('readiness-chip')).toBeVisible();
	await expect(page.getByRole('button',{name:'Connect provider'})).toHaveCount(0);
});

test('trade history separates the measured net from recorded percentages', async ({page})=>{
	await page.route(/\/api\/trades\?.*$/, route => route.fulfill({json:{
		trades: [
			{ id:'verified', net_pnl_usd:-0.28, measurement_status:'complete' },
			{ id:'missing', net_pnl_usd:0.94, measurement_status:'unavailable' }
		].map(t=>({
			...t, execution_type:'live', status:'CLOSED', direction:'long', asset:'ETH',
			fill_entry_price:100, fill_exit_price:101, size:1, leverage:2,
			pnl_usd:0.94, fees_pct:0.0012, net_pnl_pct:0.0188
		})), total:2, offset:0, limit:100
	}}));
	await page.goto('/all-trades');
	const toggle = page.getByRole('button',{name:'Toggle trade verified detail'});
	const row = page.getByRole('row').filter({has:toggle});
	await expect(row).toContainText('-$0.28');
	await expect(row).toContainText('-0.28%');
	await expect(page.getByRole('row').filter({has:page.getByRole('button',{name:'Toggle trade missing detail'})})).toContainText('Unavailable');
	await toggle.click();
	const detail = page.getByRole('row').filter({hasText:'Recorded fees · before verification'});
	await expect(detail).toContainText('0.120%');
	await expect(detail).toContainText('Recorded net P&L % · before verification');
	await expect(detail).toContainText('1.880%');
});

test('trade sorting is available from the keyboard', async ({page})=>{
	await page.route(/\/api\/trades\?/, route => route.fulfill({json:{
		trades:[{id:'sorted', execution_type:'paper', status:'CLOSED', asset:'BTC'}], total:1, offset:0, limit:100,
	}}));
	await page.goto('/all-trades');
	const button = page.locator('th button').first();
	await button.focus();
	await page.keyboard.press('Enter');
	const column = button.locator('..');
	await expect(column).toHaveAttribute('aria-sort',/ascending|descending/);
	const initial = await column.getAttribute('aria-sort');
	await page.keyboard.press('Space');
	await expect(column).not.toHaveAttribute('aria-sort',initial!);
});

test('setup contains focus with a reachable footer at phone width', async ({page})=>{
	await page.setViewportSize({width:390,height:844});
	await page.unroute('**/api/settings');
	await page.goto('/');
	const heading=page.locator('#wizard-step-heading');
	await expect(heading).toBeFocused();
	for(let i=0;i<10;i++){
		await page.keyboard.press('Tab');
		await expect(page.locator('[role="dialog"] :focus')).toHaveCount(1);
	}
	const next=page.getByTestId('wizard-next-btn');
	await expect(next).toBeInViewport({ratio:1});
	await next.click();
	await expect(heading).toBeFocused();
	await page.keyboard.press('Escape');
	await expect(heading).toHaveCount(0);
});

test('helper leaves status and emergency halt accessible at narrow widths', async ({page})=>{
	await page.setViewportSize({width:390,height:844});
	await page.goto('/');
	await page.getByRole('button',{name:'Open Forven Helper'}).click();
	await expect(page.getByRole('button',{name:'Close assistant'})).toBeVisible();
	for(const width of [390,768,1024,1440]){
		await page.setViewportSize({width,height:width === 390 ? 844 : 768});
		for (const id of ['system-health-trigger','emergency-halt-btn']) {
			const control=page.getByTestId(id);
			await expect(control).toBeInViewport({ratio:1});
			await control.click({trial:true,timeout:4000});
		}
	}
	await page.getByRole('button',{name:'Close assistant'}).click();
});

test('history uses bounded pages and restores a search on reload',async ({page})=>{
	await page.route('**/api/backtest-history?*', route => {
		const params = new URL(route.request().url()).searchParams;
		const offset = Number(params.get('offset'));
		const limit = Number(params.get('limit'));
		const total = params.get('search') ? 0 : 5001;
		const items = Array.from({length: total ? limit : 0}, (_,i) => ({
			id: 'BT-' + (5000 - offset - i), symbol:'BTC', created_at: '2025-01-01',
			strategy_id:'S00001', strategy_name:'Example', result_type:'backtest'
		}));
		return route.fulfill({json:{items, total, offset, symbols:['BTC'], types:['backtest'], remote_capped:false}});
	});
	await page.goto('/lab/backtests');
	await expect(page.locator('tbody tr')).toHaveCount(50);
	await expect(page.locator('tbody tr').first()).toContainText('BT-5000');
	await page.getByRole('button',{name:'Next',exact:true}).click();
	await expect(page.locator('tbody tr').first()).toContainText('BT-4950');
	await page.getByLabel('Search backtests').fill('oldest');
	await expect(page.getByText(/No backtests match/)).toBeVisible();
	await page.reload();
	await expect(page.getByLabel('Search backtests')).toHaveValue('oldest');
});

test('missing limits never turn into a default gauge, and testnet remains explicit', async ({page,request})=>{
	const risk = await (await request.get('/api/risk')).json();
	expect(risk.limits.daily_loss_limit).toBeGreaterThan(0);
	await page.goto('/risk');
	await expect(page.getByText('Testnet · simulated orders',{exact:true})).toBeVisible();
	await expect(page.getByText('Daily Loss Limit',{exact:true})).toBeVisible();
	await page.route('**/api/risk', route=>route.fulfill({json:{...risk,limits:{}}}));
	await page.reload();
	await expect(page.getByText(/Risk telemetry is incomplete/)).toBeVisible();
	await expect(page.getByText('Daily Loss Limit',{exact:true})).toHaveCount(0);
});

test('providers open directly, with a return path', async ({page})=>{
	await page.route('**/api/agents/provider-health',route=>route.fulfill({
		json:{warnings:[{agent_id:'sample',provider:'demo',fallback:null}]}
	}));
	await page.goto('/');
	await page.getByRole('button',{name:'Connect provider',exact:true}).click();
	await expect(page).toHaveURL(/agents\?tab=providers&from=/);
	await page.getByRole('link',{name:'Return to task'}).click();
	await expect(page).toHaveURL(/\/$/);
});

test('operations deep links, standalone board and shared Forge explanation',async({page})=>{
	const calls:string[]=[];
	page.on('request', r=>calls.push(new URL(r.url()).pathname));
	await page.goto('/lab');
	await page.getByText('How each strategy moves through the pipeline').click();
	await expect.poll(()=>calls.filter(url=>url.endsWith('/pipeline/explain')).length).toBe(1);
	await expect.poll(()=>calls.filter(url=>url.endsWith('/lab/now-working')).length).toBe(1);
	await page.locator('aside summary').filter({ hasText: 'System' }).click();
	await page.locator('aside a[href="/pipeline?tab=pipeline"]').click();
	await expect(page.getByText('Active Processes',{exact:true})).toBeVisible();
	await page.getByRole('button', {name: 'Code Review', exact: true}).click();
	await expect(page.getByText(/Agent code suggestions logged/i).first()).toBeVisible();
	await page.goto('/pipeline');
	await expect(page.getByTestId('pipeline-tab-strategies')).toBeVisible();
});

test('settings section navigation and reading preferences survive remount',async({page})=>{
	await page.goto('/settings#lab');
	const jump=page.getByLabel('Jump to section');
	await expect(jump).toBeVisible();
	const target=await jump.locator('option').nth(3).getAttribute('value');
	await jump.selectOption(target!);
	await expect(page.locator('#group-'+target)).toBeInViewport();
	await page.getByLabel('Comfortable spacing').check();
	await page.reload();
	await expect(page.getByLabel('Comfortable spacing')).toBeChecked();
	await expect(page.locator('html')).toHaveClass(/comfortable/);
});

test('compact Settings links reveal the section title and open Advanced controls', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.emulateMedia({ reducedMotion: 'reduce' });
	const releases = Array.from({ length: 10 }, (_, i) => ({
		version: `0.${10 - i}.0`, tag: `v0.${10 - i}.0`, date: '2026-11-01', sections: []
	}));
	await page.route('**/api/system/update/check?*', (route) => route.fulfill({ json: {
		supported: true, cached: true, current_version: '1.0.0', channel: 'stable', releases
	} }));
	await page.goto('/settings#system/system-updates');
	const heading = page.getByTestId('group-system-updates').getByRole('heading');
	await expect(heading).toBeFocused();
	await expect(page.getByTestId('updates-card')).toContainText('Showing cached information');
	const visibleBelowToolbar = async () => {
		const bar = await page.getByLabel('Jump to section').locator('..').boundingBox();
		const title = await heading.boundingBox();
		return Boolean(bar && title && title.y >= bar.y + bar.height && title.y + title.height < 844);
	};
	await expect.poll(visibleBelowToolbar).toBe(true);
	await page.goto('/settings#system/system-resource-tuning');
	const advanced = page.getByTestId('group-system-resource-tuning').getByRole('button', { name: /Performance tuning/ });
	await expect(advanced).toHaveAttribute('aria-expanded', 'true');
	await expect(advanced).toBeFocused();
	await expect(advanced).toBeInViewport();
});

test('a missing bot and a filtered trade view retain a route home',async({page})=>{
	await page.goto('/bot-factory/999999');
	await page.getByRole('link',{name:'Back to bots'}).click();
	await expect(page).toHaveURL(/\/bot-factory$/);
	await page.locator('aside a[href="/all-trades"]').click();
	const input=page.getByPlaceholder('Search id / strategy…');
	await input.fill('no matching record');
	await expect(page.getByText(/No trades match these filters/)).toBeVisible();
	await page.locator('aside a[href="/data"]').click();
	await expect(page).toHaveURL(/\/data$/);
	await page.goBack();
	await expect(input).toHaveValue('no matching record');
});

test('live account status recovers in place after a partial outage', async ({page})=>{
	await page.route('**/api/dashboard', r=>r.fulfill({status:503,json:{detail:'offline'}}));
	await page.goto('/live-trades');
	await expect(page.getByTestId('desk-status')).toContainText('network unknown');
	await page.unroute('**/api/dashboard');
	await page.evaluate(()=>window.dispatchEvent(new CustomEvent('forven:reconnected')));
	await expect(page.getByTestId('desk-status')).toContainText('testnet');
});

test('slow indicator metadata cannot replace an early strategy edit', async ({page}) => {
	let release!: () => void;
	const pending = new Promise<void>(resolve => { release = resolve; });
	await page.route('**/api/indicators', async route => {
		await pending;
		await route.fulfill({json:{indicators:[]}});
	});
	const response = page.waitForResponse(r => r.url().endsWith('/api/indicators'));
	await page.goto('/strategy-creator', {waitUntil:'domcontentloaded'});
	const title = page.getByLabel('strategy name',{exact:true});
	try {
		await title.fill('Early edit');
	} finally {
		release();
	}
	await response;
	await page.locator('aside a[href="/data"]').first().click();
	await page.getByRole('dialog',{name:'Unsaved changes'}).getByRole('button',{name:'Stay'}).click();
	await expect(title).toHaveValue('Early edit');
});

test('an untouched editor leaves without a warning', async ({page}) => {
	await page.goto('/strategy-creator');
	await expect(page.getByLabel('strategy name',{exact:true})).toHaveValue('RSI Mean Reversion');
	await page.locator('aside a[href="/data"]').first().click();
	await expect(page).toHaveURL(/\/data$/);
});

test('setup keeps navigation reachable at 200% phone reflow', async ({ page }) => {
	// Match a 390 × 844 viewport at double text and layout scale.
	await page.setViewportSize({ width: 195, height: 422 });
	await page.unroute('**/api/settings');
	await page.goto('/');
	const heading = page.locator('#wizard-step-heading');
	const next = page.getByTestId('wizard-next-btn');
	for (let step = 0; step < 5; step++) {
		await expect(heading).toBeFocused();
		const button = step === 4 ? page.getByTestId('wizard-finish-btn') : next;
		// Check before focus or click can auto-scroll a clipped footer into view.
		await expect(button).toBeInViewport({ ratio: 1 });
		if (step === 4) break;
		const title = await heading.innerText();
		await button.click();
		await expect(heading).not.toHaveText(title);
	}
	await page.getByRole('button', { name: 'Skip setup', exact: true }).click();
	await expect(page.getByRole('button', { name: 'Connect AI first' })).toBeFocused();
	await expect(page.getByTestId('wizard-skip-confirm-yes')).toBeInViewport({ ratio: 1 });
});

test('page finder opens secondary destinations and preserves navigation context', async ({ page }) => {
	await page.goto('/data');
	const search = page.getByRole('searchbox', { name: 'Find a page or task' });
	await search.fill('code review');
	await search.press('Enter');
	await expect(page).toHaveURL(/\/pipeline\?tab=code-review/);
	await expect(page.getByRole('link', { name: 'Operations', exact: true })).toHaveAttribute('aria-current', 'page');
	await expect(search).toHaveValue('');
	await page.locator('aside a[href="/lab/backtests"]').click();
	await expect(page.locator('aside a[aria-current="page"]')).toHaveAttribute('href', '/lab/backtests');
	await page.getByRole('link', { name: 'New backtest' }).click();
	await expect(page.locator('#bt-strategy')).toBeVisible();
});

test('the paper desk opens paper risk and changing scope survives reload', async ({ page }) => {
	await page.goto('/paper-trades');
	await page.getByRole('link', { name: 'Review paper risk' }).click();
	const scopes = page.getByRole('group', {name: 'risk scope'});
	await expect(scopes.getByRole('button', { name: 'Paper' })).toHaveAttribute('aria-pressed', 'true');
	await scopes.getByRole('button', { name: 'Live' }).click();
	await expect(page).toHaveURL(/scope=live/);
	await page.reload();
	await expect(scopes.getByRole('button', { name: 'Live' })).toHaveAttribute('aria-pressed', 'true');
});

test('empty history actions fit without horizontal scrolling on narrow phones', async ({page}) => {
	await page.route(/\/api\/trades\?/, route => route.fulfill({ json: { trades: [], total: 0, offset: 0, limit: 100 } }));
	await page.route('**/api/backtest-history?*', route => route.fulfill({ json: { items: [], total: 0, offset: 0, symbols: [], types: [] } }));
	for (const [path, name] of [['/all-trades', 'Open Paper Trades'], ['/lab/backtests', 'Try an example']]) {
		await page.goto(path);
		const action = page.locator('main').getByRole('link', {name, exact:true});
		for (const width of [320, 390]) {
			await page.setViewportSize({ width, height: 844 });
			await expect(action).toBeVisible();
			await expect(page.locator('main table')).toHaveCount(0);
			expect(await action.evaluate(n => n.getBoundingClientRect().right)).toBeLessThanOrEqual(width);
		}
	}
});

test('paper navigation keeps both monitoring views in scope without changing the direct default', async ({page}) => {
	await page.goto('/paper-trades');
	const sidebar = page.getByRole('navigation', {name:'Primary navigation'});
	await sidebar.getByRole('link', {name:'PnL Calendar'}).click();
	const controls = page.getByRole('group', {name:'Execution mode'});
	await expect(controls.getByRole('button', {name:'Paper'})).toHaveAttribute('aria-pressed', 'true');
	await page.reload();
	await expect(controls.getByRole('button', {name:'Paper'})).toHaveAttribute('aria-pressed', 'true');
	await sidebar.getByRole('link', {name:'Risk', exact:true}).click();
	await expect(page).toHaveURL(/risk\?scope=paper/);
	await page.goto('/pnl-calendar');
	await expect(controls.getByRole('button', {name:'Live'})).toHaveAttribute('aria-pressed', 'true');
	await controls.getByRole('button', {name:'Paper'}).click();
	await expect(page).toHaveURL(/scope=paper/);
	await page.reload();
	await expect(controls.getByRole('button', {name:'Paper'})).toHaveAttribute('aria-pressed', 'true');
});

test('skip link reaches the page after global controls and a phone popover closes the helper', async ({ page }) => {
	for (const url of ['/', '/lab']) {
		await page.goto(url);
		await expect(page.getByTestId('system-health-trigger')).toBeVisible();
		await page.keyboard.press('Tab');
		await expect(page.getByRole('link', { name: 'Skip to page content' })).toBeFocused();
		await page.keyboard.press('Enter');
		await expect(page.locator('#page-content')).toBeFocused();
		await page.keyboard.press('Tab');
		await expect(page.locator('#page-content :focus')).toHaveCount(1);
	}
	await page.setViewportSize({ width: 390, height: 844 });
	await page.getByRole('button', { name: 'Open Forven Helper' }).click();
	await expect(page.locator('#page-content')).toHaveAttribute('inert', '');
	await page.getByTestId('system-health-trigger').click();
	await page.getByTestId('system-health-popover').locator('a[href="/diagnostics"]').first().click();
	await expect(page).toHaveURL(/\/diagnostics/);
	await expect(page.locator('#page-content')).not.toHaveAttribute('inert', '');
});
