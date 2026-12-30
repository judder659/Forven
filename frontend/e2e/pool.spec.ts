import { expect, test, type Page, type TestInfo } from 'playwright/test';

const path = '/risk?scope=live&portfolio=pool';
const allowed = new Set(['/api/portfolio/pool/preview', '/api/portfolio/pool/sandbox/commands', '/api/portfolio/replays']);

async function setup(page: Page) {
	const errors: string[] = [];
	const commands: string[] = [];
	page.on('pageerror', e => errors.push(e.message));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	const settings = await page.request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/*', async route => {
		const url = new URL(route.request().url());
		if (url.hostname !== '127.0.0.1' || !['4173', '8017'].includes(url.port)) return route.abort();
		if (url.pathname === '/api/settings') return route.fulfill({ json });
		if (url.pathname.startsWith('/api/') && !['GET', 'OPTIONS', 'HEAD'].includes(route.request().method())) {
			if (!allowed.has(url.pathname)) {
				errors.push(url.pathname);
				return route.abort();
			}
			if (url.pathname.endsWith('/commands')) commands.push(route.request().postDataJSON().action);
		}
		return route.continue();
	});
	return { errors, commands };
}

async function inspect(page: Page, info: TestInfo, name: string) {
	const root = page.getByTestId('pool-overview');
	await expect(root).toBeVisible();
	const overflow = await root.evaluate(node => ({
		content: node.scrollWidth - node.clientWidth,
		screen: node.getBoundingClientRect().right - window.innerWidth,
	}));
	expect(overflow.content, name).toBeLessThanOrEqual(1);
	expect(overflow.screen, name).toBeLessThanOrEqual(1);
	if (process.env.FORVEN_E2E_CAPTURE === '1') {
		// This desk uses an inner scroll container. Capture its whole section after
		// measuring the real viewport so a clipped image cannot conceal the receipt.
		const size = page.viewportSize();
		if (!size) throw Error('Missing viewport');
		const height = await root.evaluate(node => node.scrollHeight);
		try {
			await page.setViewportSize({ ...size, height:Math.max(size.height, height+330) });
			await root.screenshot({ path: info.outputPath(name + '.png'), animations:'disabled' });
		} finally {
			await page.setViewportSize(size);
		}
	}
}

test('exact size, user choice, paper settings and rollback stay in simulation', async ({page}, info) => {
	const { errors, commands } = await setup(page);
	await page.setViewportSize({width:1440,height:940});
	await page.goto(path+'#portfolio');
	const box = page.getByTestId('pool-sandbox');
	await expect(box).toBeVisible({timeout:15000});
	const button = (name:string) => box.getByRole('button',{name, exact:true});
	await button('$1,000').click();
	const competition=page.getByTestId('pool-competition');
	await expect(competition).toContainText('4 / 60 fit');
	await expect(competition).toContainText('2 / 60 fit');
	await competition.getByRole('button',{name:'BTC only'}).click();
	await expect(competition.getByRole('button',{name:'BTC only'})).toHaveAttribute('aria-pressed','true');
	await inspect(page,info,'pool-competition');
	await button('$20').focus();
	await page.keyboard.press('Enter');
	await expect(box).toContainText('$3.60 before lot rounding');
	await expect(box).toContainText('Keep this strategy in paper');
	await expect(button('Review normal size once')).toHaveCount(0);
	await expect(box).not.toContainText('fits at');
	await button('$250 · Small trial').click();
	await expect(box).toContainText('the first reduced order fits at $1,025.65');
	await expect(box).toContainText('Adding $10 would leave the sizing basis at $125.00');
	await inspect(page,info,'pool-desktop');
	await button('Review normal size once').click();
	await expect(box.getByRole('group',{name:'Confirm simulation'})).toContainText('$13.00');
	await button('Cancel').click();
	expect(commands).toEqual([]);
	for (const width of [390,320]) {
		await page.setViewportSize({width,height:844});
		await inspect(page,info,'pool-'+width);
	}
	await button('Review normal size once').click();
	await button('Confirm simulation only').click();
	await expect(page.getByText(/Normal-size example recorded at/)).toBeVisible();
	await box.getByText(/Tune paper requirements/).click();
	await button('faster').click();
	await expect(box.getByLabel('slow days')).toHaveValue('7');
	await box.getByLabel('slow days').fill('9');
	await button('Preview paper settings').click();
	await expect(box).toContainText('9 days');
	await inspect(page,info,'pool-paper-small');
	await button('Review sandbox changes').click();
	await button('Confirm simulation only').click();
	await expect(box).toContainText('custom');
	await box.getByText(/Tune paper requirements/).click();
	await button('Preview previous settings').click();
	await button('Review sandbox rollback').click();
	await button('Confirm simulation only').click();
	await expect(box).toContainText('balanced');
	expect(commands).toEqual(['normal_example','publish','rollback']);
	expect(errors).toEqual([]);
});

test('net-flat sleeves still need monitoring, exact receipt is never substituted', async ({page},info) => {
	const { errors, commands }=await setup(page);
	await page.route('**/api/portfolio/pool/snapshot?*',async route=>{
		const response=await route.fetch();
		const json=await response.json();
		json.coins=[{asset:'BTC',long:'.001',short:'.001',legs:2,venue_units:'0',carry_units:'0',
			disaster_stop:null,issue:null,strategies:['S1','S2']}];
		json.exit_health='review';
		await route.fulfill({json});
	});
	await page.goto(path+'&pool_batch=missing&pool_intent=gone#portfolio');
	const panel=page.getByTestId('pool-overview');
	await expect(panel).toContainText('BTC · 2 open legs');
	await expect(panel).toContainText('Net flat · Strategy exits still need monitoring.');
	await expect(panel).toContainText('Check protection immediately');
	await expect(panel).toContainText('This exact receipt is unavailable');
	await panel.getByText('Strategy legs',{exact:true}).click();
	await expect(panel).toContainText('S1 · S2');
	await inspect(page,info,'pool-urgent');
	expect(commands).toEqual([]);
	expect(errors).toEqual([]);
});

test('account mismatch hides controls and permits clean retry', async ({page}) => {
	const { errors, commands } = await setup(page);
	let mismatch=true;
	await page.route('**/api/portfolio/pool/snapshot?*',async route=>{
		const response=await route.fetch();
		const json=await response.json();
		if (mismatch) json.scope_id='wrong';
		await route.fulfill({json});
	});
	await page.goto(path+'#portfolio');
	const panel=page.getByTestId('pool-overview');
	await expect(panel.getByRole('alert').first()).toBeVisible();
	await expect(panel.getByTestId('pool-sandbox')).toHaveCount(0);
	mismatch=false;
	await panel.getByRole('button',{name:'Refresh',exact:true}).click();
	await expect(panel.getByTestId('pool-sandbox')).toBeVisible();
	expect(commands).toEqual([]);
	expect(errors).toEqual([]);
});

test('shared pool replay runs through the existing comparison job', async ({page})=>{
	const { errors, commands }=await setup(page);
	await page.goto(path+'#portfolio');
	const panel=page.getByTestId('pool-overview');
	await panel.getByRole('link',{name:/Compare replays/}).click();
	const [submission] = await Promise.all([
		page.waitForResponse(response => response.request().method() === 'POST'
			&& new URL(response.url()).pathname === '/api/portfolio/replays'),
		page.getByRole('button',{name:'Run shared pool example'}).click()
	]);
	expect(submission.status()).toBe(202);
	const { run_id } = await submission.json();
	expect(run_id).toBeTruthy();
	await expect(page).toHaveURL(url => url.searchParams.get('run') === run_id, { timeout: 15000 });
	await expect(page.locator('#portfolio')).toContainText('Shared pool',{timeout:15000});
	await expect(page.locator('#portfolio')).toContainText('Strict sizing');
	await expect(page.getByTestId('research-scorecard')).toContainText('From signal to close');
	await expect(page.getByTestId('research-scorecard')).toContainText('Peak exit margin');
	expect(commands).toEqual([]);
	expect(errors).toEqual([]);
});

test('reservation example shows idle costs and displacement without activation',async ({page})=>{
	const {errors,commands}=await setup(page);
	await page.goto('/risk?scope=live&portfolio=replay#portfolio');
	await page.getByRole('button',{name:'Compare a temporary reservation'}).click();
	const result=page.getByRole('region',{name:'Temporary reservation'});
	await expect(result).toContainText('Keep reservations off',{timeout:15000});
	await expect(result).toContainText('3 displaced trades');
	await expect(result).toContainText('72 hours idle');
	await expect(result).toContainText('−$0.3761'.replace('−','-'));
	expect(commands).toEqual([]);
	expect(errors).toEqual([]);
});

test('inspect both exit orders with zero net, restored exposure and final costs',async ({ page },info)=>{
	const { errors,commands } = await setup(page);
	await page.setViewportSize({ width:1440,height:940 });
	await page.goto(path+'#portfolio');
	const drill=page.getByTestId('pool-drill');
	await drill.getByRole('button',{name:'Short exits first'}).click();
	await expect(drill).toContainText('Both strategies still have exits');
	await expect(drill).toContainText('Final P&L $19.50');
	await drill.getByRole('button',{name:/3 · Close short/}).click();
	await expect(drill).toContainText('Venue balance · 0.001 BTC · $90.00');
	await expect(drill).toContainText('remaining long');
	await inspect(page,info,'pool-exit');
	await drill.getByRole('button',{name:'Long exits first'}).click();
	await drill.getByRole('button',{name:/3 · Close long/}).click();
	await expect(drill).toContainText('Venue balance · -0.001 BTC · -$110.00');
	await drill.getByText('Fill receipt').click();
	await page.setViewportSize({width:320,height:840});
	await inspect(page,info,'pool-exit-small');
	await drill.getByRole('button',{name:/4 · Close short/}).click();
	await expect(drill).toContainText('no outstanding orders');
	expect(errors).toEqual([]);
	expect(commands).toEqual([]);
});

test('signal history pins a window, filters versions and rejects stale pages',async({page},info)=>{
	const {errors,commands}=await setup(page);
	const time=Date.now();
	const rows=Array.from({length:10},(_,n)=>({
		id:'decision-'+n, strategy:'S'+n, asset:'BTC', batch_id:'B', side:'long', family:'Trend',
		stage:'trial', timeframe:'4h', result:'v1', polls:2, at_ms:time-30_000,
		group:n<9?'order_size':'filled', outcome:n<9?'skipped':'filled', reason:n<9?'minimum_exit':null
	}));
	const window={from_ms:time-7*86400000,to_ms:time,version:'week01',scans:20,complete:20,
		signals:10,repeated:10,last_ms:time,groups:{order_size:9,filled:1},schedule_verified:false,
		observed_fill_rate:'0.1',examples:{order_size:rows[0],filled:rows[9]}};
	let changed=false;
	await page.route('**/api/portfolio/pool/snapshot?*',async route=>{
		const response=await route.fetch();
		await route.fulfill({json:{...await response.json(),week:window}});
	});
	await page.route('**/api/portfolio/pool/signals?*',async route=>{
		const q=new URL(route.request().url()).searchParams;
		const offset=Number(q.get('offset'));
		const group=q.get('group');
		const query=String(q.get('search')||'');
		const match=rows.filter(row=>(!group||row.group===group)&&row.strategy.includes(query));
		await route.fulfill({json:{scope_id:changed?'mismatch':q.get('scope_id'),version:window.version,to_ms:time,
			group,offset,limit:8,total:match.length,rows:match.slice(offset,offset+8),activation_allowed:false}});
	});
	await page.goto(path+'#portfolio');
	await page.getByRole('button',{name:'Review all 10 signals'}).click();
	const history=page.getByTestId('signal-history');
	await expect(history).toContainText('1–8 of 10 signals');
	await history.getByRole('button',{name:'Next'}).click();
	await expect(history).toContainText('9–10 of 10 signals');
	await expect(history.getByRole('link').last()).toHaveAttribute('href',/decision=decision-9/);
	await history.getByLabel('Outcome').selectOption('order_size');
	await expect(history).toContainText('1–8 of 9 signals');
	await history.getByRole('textbox').fill('S2');
	await history.getByRole('button',{name:'Filter'}).click();
	await expect(history).toContainText('1 matching signal');
	await expect(history.getByRole('link')).toHaveAttribute('href',/decision=decision-2/);
	await inspect(page,info,'history');
	await page.setViewportSize({width:320,height:770});
	await inspect(page,info,'history-mobile');
	changed=true;
	await history.getByRole('button',{name:'Filter'}).click();
	await expect(history.getByRole('alert')).toBeVisible();
	await expect(history.getByRole('link')).toHaveCount(0);
	expect(errors).toEqual([]);
	expect(commands).toEqual([]);
});

test('sandbox controls wait for the recorded revision and recover without replaying a command', async ({ page }) => {
	const { errors, commands } = await setup(page);
	let revision: number | null = null;
	let stale = true;
	let release!: () => void;
	const snapshotGate = new Promise<void>(resolve => { release = resolve; });
	await page.route('**/api/portfolio/pool/sandbox/commands', async route => {
		const cmd = route.request().postDataJSON();
		commands.push(cmd.action);
		revision = cmd.expected_revision + 1;
		await route.fulfill({ json: {
			scope_id: cmd.draft.scope_id, request_id: cmd.request_id, action: cmd.action,
			version: revision, network: 'simulation', activation_allowed: false, normal_example: { notional: '13' }
		} });
	});
	await page.route('**/api/portfolio/pool/snapshot?*', async route => {
		const response = await route.fetch();
		const json = await response.json();
		if (revision !== null) {
			await snapshotGate;
			// A delayed replica initially returns the pre-command snapshot.
			if (!stale) json.revision = revision;
		}
		await route.fulfill({ json });
	});

	await page.goto(path + '#portfolio');
	const panel = page.getByTestId('pool-overview');
	const box = panel.getByTestId('pool-sandbox');
	const button = (name: string) => box.getByRole('button', { name, exact: true });
	await button('$250 · Small trial').click();
	await button('Review normal size once').click();
	const refreshing = page.waitForRequest(request =>
		revision !== null && new URL(request.url()).pathname === '/api/portfolio/pool/snapshot'
	);
	await button('Confirm simulation only').click();
	await refreshing;
	try {
		await expect(box).toHaveCount(0);
		await expect(panel.getByText(/Normal-size example recorded at/)).toHaveCount(0);
		await expect(panel.getByText('Refreshing simulation settings…')).toBeVisible();
	} finally {
		release();
	}
	await expect(panel.getByRole('alert')).toContainText('The simulation was saved');
	await expect(box).toHaveCount(0);
	stale = false;
	await panel.getByRole('button', { name: 'Refresh', exact: true }).click();
	await expect(panel.getByText(/Normal-size example recorded at/)).toBeVisible();
	await expect(box).toContainText('Revision ' + revision);
	await box.getByText(/Tune paper requirements/).click();
	await button('faster').click();
	await expect(box.getByLabel('slow days')).toHaveValue('7');
	expect(commands).toEqual(['normal_example']);
	expect(errors).toEqual([]);
});
