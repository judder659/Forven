import { expect, test, type Page } from 'playwright/test';
import { snapshot } from '../src/tests/pilotFixture';

async function setup(page: Page) {
	await page.addInitScript(() => {
		localStorage.setItem('forven.risk_disclaimer.ack', '1');
		localStorage.setItem('forven:risk:scope', 'paper');
	});
	const settings = await page.request.get('/api/settings');
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', r => r.fulfill({ json }));
	const dashboard = {
		paused: false, trading_allowed: true, trading_reason: 'OK',
		recovery: { active: false, requires_operator: false },
		risk: { kill_switch_active: false, daily_loss_halt: false },
		circuit_breakers: { hl_account:'closed', hl_price:'closed', hl_trade:'closed' },
		account: { network: 'testnet', accountValue: 20000, source: 'exchange', synced_at: new Date().toISOString() }
	};
	const risk = {
		system_paused:false, recovery_active:false, recovery_requires_operator:false, kill_switch_active:false, daily_loss_halt:false,
		daily_start_equity:20200, high_water_mark:21000, open_positions:4, open_positions_paper:1,
		current_per_trade_risk:.0048, current_per_trade_risk_paper:.01,
		portfolio: { total_net_risk:.012 }, portfolio_paper:{total_net_risk:.01},
		limits: { daily_loss_limit:.04, max_drawdown:.1, max_risk_per_trade:.01, portfolio_budget:.02 },
		portfolio_budget_live: {
			available:true, enabled:true, equity_available:true, total_open_risk_usd:240, total_open_risk_limit_usd:400,
			positions:['BTC','ETH','SOL','LINK'].map((asset,i) => ({
				asset, risk_usd:[96,72,48,24][i], direction:'long', strategy_id:'S100'+i, stop_price:50
			}))
		},
		liquidity_guard_live: {
			enabled:true, recent_decisions:[
				{asset:'SOL',side:'buy',allowed:false,reason:'Spread too wide',checked_at:1675300000},
				{asset:'BTC',side:'buy',allowed:true,reason:'Within limits',checked_at:1675300123}
			]
		}
	};
	await page.route('**/api/dashboard', r => r.fulfill({json:dashboard}));
	await page.route('**/api/risk', r => r.fulfill({json:risk}));
	await page.route('**/api/trades?*', r => r.fulfill({json:{total:1,trades:[
		{asset:'AVAX',risk_pct:.01,execution_type:'paper',strategy_id:'S200',direction:'short'}
	]}}));
	return {dashboard,risk};
}

test('Risk defaults to Live and opens the selected asset without changing trading mode',async ({page},info)=>{
	await setup(page);
	const writes:string[]=[];
	page.on('request', r=>{ if (r.method()==='POST') writes.push(r.url()); });
	await page.goto('/risk');
	const scopes = page.getByRole('group',{name:'risk scope'});
	await expect(scopes.getByRole('button',{name:'Live'})).toHaveAttribute('aria-pressed','true');
	const chart=page.getByRole('region',{name:'Risk by asset'});
	await expect(chart).toContainText('BTC');
	await expect(chart).toContainText('$96.00');
	await expect(chart).toContainText('40% of risk');
	await expect(page.getByText('Spread too wide')).toBeVisible();
	for(const width of [1440,780,390,320]) {
		await page.setViewportSize({width,height:920});
		const shell=page.locator('.risk-shell');
		expect(await shell.evaluate(n=>n.scrollWidth-n.clientWidth)).toBeLessThanOrEqual(1);
		if(process.env.FORVEN_E2E_CAPTURE==='1')await page.screenshot({path:info.outputPath('risk-'+width+'.png')});
	}
	await expect(page.getByRole('button',{name:'Dollars'})).toHaveAttribute('aria-pressed','true');
	const dailyRow = page.getByRole('button',{name:/Daily loss.*200/});
	await dailyRow.click();
	await expect(dailyRow).toHaveAttribute('aria-expanded','true');
	await expect(dailyRow).toContainText('$608');
	await chart.getByRole('link',{name:/BTC/}).click();
	await expect(page.getByText('S1000')).toBeVisible();
	await expect(page.getByText('S1001')).toHaveCount(0);
	await page.getByRole('link',{name:'All',exact:true}).click();
	await expect(page.getByText('S1001')).toBeVisible();
	await scopes.getByRole('button',{name:'Paper'}).click();
	await page.getByRole('navigation',{name:'Risk sections'}).getByText('Overview').click();
	await expect(chart).toContainText('AVAX');
	await expect(chart).not.toContainText('BTC');
	await expect(page.getByText('Spread too wide')).toHaveCount(0);
	await page.getByRole('button',{name:'Percent'}).click();
	await expect(page.getByRole('region',{name:'Account limits'})).toContainText('1.2%');
	await page.reload();
	await expect(scopes.getByRole('button',{name:'Paper'})).toHaveAttribute('aria-pressed','true');
	await page.goto('/risk#liquidity');
	await expect(page.getByRole('heading',{name:'Liquidity Guard'})).toBeVisible();
	await page.goto('/risk#budget');
	await expect(page.getByRole('heading',{name:'Live Portfolio Budget'})).toBeVisible();
	expect(writes).toEqual([]);
});

test('Risk keeps one global halt control and only shows banner actions when needed', async ({ page }) => {
	const { risk } = await setup(page);
	await page.goto('/risk');
	const banner = page.getByRole('region', { name: 'Trading status' });
	const nav = page.getByRole('navigation', { name: 'Risk sections' });
	for (const name of ['Positions & Caps', 'Rules & Controls', 'Overview']) {
		const tab = nav.getByRole('link', { name: new RegExp('^' + name) });
		await tab.click();
		await expect(tab).toHaveAttribute('aria-current', 'page');
		await expect(banner).toContainText('All clear — trading active');
		await expect(banner.locator('a, button')).toHaveCount(0);
		await expect(page.getByRole('button', { name: /^(Emergency )?Halt$/i })).toHaveCount(1);
		await expect(page.getByTestId('emergency-halt-btn')).toBeVisible();
	}
	risk.portfolio_budget_live.total_open_risk_usd = risk.portfolio_budget_live.total_open_risk_limit_usd;
	await page.evaluate(() => window.dispatchEvent(new Event('forven:risk-action')));
	await banner.getByRole('link', { name: 'Review budget' }).click();
	await expect(page.getByRole('heading', { name: 'Live Portfolio Budget' })).toBeVisible();
});

test('a stale source hides account figures and preserves a confirmed halt', async ({page})=>{
	const {dashboard}=await setup(page);
	await page.goto('/risk');
	await expect(page.getByText('All clear — trading active')).toBeVisible();
	await page.route('**/api/risk', r=>r.fulfill({status:503,json:{detail:'offline'}}));
	const refresh=()=>page.evaluate(()=>window.dispatchEvent(new Event('forven:risk-action')));
	await refresh();
	await expect(page.getByText('Trading status unknown')).toBeVisible();
	await expect(page.getByRole('region',{name:'Key risk numbers'})).toHaveCount(0);
	await expect(page.getByRole('group',{name:'Limit units'})).toHaveCount(0);
	await expect(page.getByRole('region',{name:'Risk by asset'})).not.toContainText('BTC');
	dashboard.paused=true;
	dashboard.trading_allowed=false;
	dashboard.trading_reason='Paused';
	await refresh();
	await expect(page.getByRole('heading',{name:'System Paused'})).toBeVisible();
	await expect(page.getByRole('link', { name: 'Review diagnostics' })).toHaveAttribute('href', '/diagnostics');
	await expect(page.getByRole('button',{name:'Reset Trading Halt'})).toHaveCount(0);
});

test('the shared overview drops signed claims on expiry and cannot show legacy controls',async ({page})=>{
	await setup(page);
	let expired=false;
	await page.route('**/api/portfolio/pool/status',r=>{
		const json=snapshot(Date.now());
		if(expired) Object.assign(json,{current:null,verified:false,valid_ms:0,reason:'display_expired'});
		return r.fulfill({json});
	});
	await page.goto('/risk');
	await expect(page.getByRole('region',{name:'Account limits'})).toContainText('Loss under stress');
	await page.getByRole('link',{name:'View positions'}).click();
	await expect(page.getByText('BTC · Exchange net Flat')).toBeVisible();
	await page.getByRole('navigation',{name:'Risk sections'}).getByText('Overview').click();
	expired=true;
	await expect(page.getByText(/signed account report expired/)).toBeVisible();
	await expect(page.getByRole('region',{name:'Account limits'})).toHaveCount(0);
	await expect(page.getByText('Reset baselines')).toHaveCount(0);
});

test('read-only exchange exposure is never presented as loss at stops', async ({page}) => {
	await setup(page);
	await page.route('**/api/portfolio/pool/status', r=>r.fulfill({json:{
		version:1, allocation:'pool', as_of_ms:Date.now(), valid_ms:0, verified:false,
		reason:'signed_status_required', read_only_network:'testnet', activation_allowed:false, current:null
	}}));
	await page.route('**/api/portfolio/pool/account', r=>r.fulfill({json:{
		source:'hyperliquid', account_tag:'abc123456789', activation_allowed:false, network:'testnet',
		observed_ms:Date.now(), as_of_ms:Date.now(), valid_ms:29000, cash:{ total:'400',hold:'50' },
		margin:'110', positions:[{asset:'BTC',side:'long',units:'0.01',entry:'50000',value:'500',unrealized:'0'}],
		orders:[], fills:[]
	}}));
	await page.goto('/risk');
	const box=page.getByTestId('pilot-monitor');
	await expect(box.getByText('Order submission disabled')).toBeVisible();
	await expect(box.getByRole('link',{name:/Review shared-pool replays/})).toHaveAttribute('href','/pipeline#live-engine-review');
	await expect(box.getByText('Share of position value at the exchange')).toBeVisible();
	await expect(box.getByText('Live account limits')).toHaveCount(0);
	await box.getByRole('link',{name:/BTC/}).click();
	await expect(box.getByRole('region',{name:'Exchange positions'})).toContainText('BTC');
	await page.getByRole('navigation',{name:'Risk sections'}).getByText('Activity').click();
	await expect(box.getByText('No fills in the last 24 hours')).toBeVisible();
});

test('critical entry holds stay visible and link to the full review',async ({page})=>{
	await setup(page);
	await page.route('**/api/live/netting', r=>r.fulfill({json:{
		enabled:true,active:true,books_on:false,slots:null,coins:[],
		settings:{live_netting_slots_override:0},
		entry_holds:{scanned_at:'2026-01-01T00:00:00Z',stale:true,cohort_size:4,
			strategies:[{strategy_id:'S01234',engine_changed:true,has_position:true}]}
	}}));
	await page.goto('/risk');
	await page.getByRole('link',{name:/Review netting and entry holds/}).click();
	await expect(page.getByTestId('live-entry-holds')).toBeVisible();
	await page.getByRole('navigation',{name:'Risk sections'}).getByText('Overview').click();
	await page.getByText('Spread too wide').click();
	await expect(page.getByRole('heading',{name:'Liquidity Guard'})).toBeVisible();
});
