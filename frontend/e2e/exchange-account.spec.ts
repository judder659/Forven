import { expect, test } from 'playwright/test';
import type { AccountRead } from '../src/lib/api/exchangeAccount';

for (const width of [1920,1440,390]) {
	test('disarmed pool keeps the full desk and separates exchange data from local history at '+width, async ({page},info)=>{
		const errors:string[]=[];
		let partial=false;
		let exposure=false;
		let local=true;
		let network='mainnet';
		let scoreOutage=false;
		let recordedLeg=false;
		const admissionTime=Date.now()-50000;
		let mismatched=false;
		let sampleDays=22;
		let inconsistent=false;
		page.on('pageerror',e=>errors.push(e.message));
		await page.setViewportSize({width,height:920});
		await page.addInitScript(()=>localStorage.setItem('forven.risk_disclaimer.ack','1'));
		await page.routeWebSocket('**/*', () => {});
		const settings=await page.request.get('/api/settings');
		const json={...await settings.json(),setup_wizard_completed_at:'2026-01-01T00:00:00Z'};
		await page.route('**/*',async route=>{
			const req=route.request();
			const url=new URL(req.url());
			if (url.hostname!=='127.0.0.1'||!['4173','8017'].includes(url.port)) return route.abort();
			if (url.pathname.startsWith('/api/') && !['GET','OPTIONS','HEAD'].includes(req.method())) {
				errors.push(url.pathname);
				return route.abort();
			}
			if (url.pathname==='/api/settings') return route.fulfill({json});
			const at=Date.now();
			if(url.pathname==='/api/paper/sessions') return route.fulfill({json:['BTC','ETH'].map((asset,i)=>({
				id:'session-'+asset, strategy_id:'S0000'+(i+1), strategy_name:i?'Mean reversion':'Donchian breakout',
				timeframe:'1h',symbol:asset+'/USDT',current_price:101,status:recordedLeg && i ? 'position_open' : 'watching',trade_mode:'both',
				position:recordedLeg && i ? {
					id:'record',side:'long',symbol:'ETH/USDT',entry_price:100,size:1,current_price:101,
					entry_time:'2026-01-01T00:00:00Z',unrealized_pnl:1,unrealized_pnl_pct:1
				}:null,
				capital:1000,account_network:'mainnet'
			}))});
			if(url.pathname.startsWith('/api/paper/sessions/') && url.pathname.endsWith('/chart')){
				const bars=Array.from({length:150},(_,i)=>{
					const close=100+i/150+Math.sin(i/5);
					return {timestamp:new Date(Math.floor(at/3600000)*3600000-(149-i)*3600000).toISOString(),
						open:close+Math.sin(i)/5,high:close+0.3,low:close-0.3,close,volume:500+i};
				});
				return route.fulfill({json:{bars,entries:[],exits:[],indicators:[]}});
			}
			if(url.pathname==='/api/dashboard') return route.fulfill({json:{
				account:{network,source:'exchange',synced_at:new Date(at).toISOString(),accountValue:1020.54321},
				daily_risk:{start_equity:1020},paused:true,trading_allowed:false,trading_reason:'System paused by operator',risk:{drawdown_pct:0.01}
			}});
			if(url.pathname==='/api/risk') return route.fulfill({json:{system_paused:true,portfolio_budget_live:{ceilings_missing:['S00001'],capital_slice:{slice_usd:12}},limits:{max_drawdown:0.05,daily_loss_limit:0.03}}});
			if(url.pathname==='/api/dashboard/live-fleet' && scoreOutage) return route.fulfill({status:503,json:{detail:'offline'}});
			if(url.pathname==='/api/dashboard/live-fleet') return route.fulfill({json:{strategies:[],realized:{all:{net_pnl_usd:12.87,closed:63}}}});
			if(url.pathname==='/api/portfolio/pool/status'){
				return route.fulfill({json:{version:1,allocation:'pool',as_of_ms:at,verified:false,
					reason:'signed_status_required',valid_ms:0,activation_allowed:false,current:null,
					...(local?{read_only_network:'mainnet'}:{})}});
			}
			if(url.pathname==='/api/portfolio/pool/account/history') return route.fulfill({json:{
				account_tag:mismatched?'a123bc456de1':'a123bc456de0',network:'mainnet',activation_allowed:false,
				version:1,current_engine:14,observed_ms:at,prior_ms:admissionTime,strategies:[
					{strategy:'S00001',asset:'BTC',engine:10,status:'recorded_failure',reviewed_tests:['walk_forward','monte_carlo','cost_stress','param_jitter','regime_split'],failed:['walk_forward','regime_split'],missing:[],paper_closes:0,paper_positive:null},
					{strategy:'S00002',asset:'ETH',engine:10,status:'recorded_pass',reviewed_tests:['walk_forward','monte_carlo','cost_stress','param_jitter'],failed:[],missing:[],paper_closes:4,paper_positive:true,paper_unresolved:0,older_validations:[10],
						sample:{slow:true,required_closes:2,days:sampleDays,required_days:21,sufficient:inconsistent||sampleDays>=21}}
				]
			}});
			if(url.pathname==='/api/portfolio/pool/account/markets') return route.fulfill({json:{
				account_tag:'a123bc456de0',network:'mainnet',activation_allowed:false,version:1,observed_ms:at-1000,valid_ms:119000,
				rows:[{asset:'ETH',mode:'cross',leverage:10,tested:['1'],issues:['above_limit','leverage_review']},
					{asset:'BTC',mode:'isolated',leverage:1,tested:['1'],issues:['isolated_proof_required']}]
			}});
			if(url.pathname==='/api/portfolio/pool/account'){
				const sample:AccountRead={
					source:'hyperliquid',activation_allowed:false,account_tag:'a123bc456de0',network:'mainnet',
					observed_ms:at-350,as_of_ms:at,valid_ms:29650,cash:partial?null:{total:'1020.54321',hold:'0'},
					margin:'0', account_mode:'unified',
					upgrade: partial || exposure ? null : {
						version:1,activation_allowed:false,preview:false,reason:'observed',strategy_count:2,market_count:2,
						matched:2,prior_ms:admissionTime,tier_counts:{'25':2},closed:12,wallet_result_closes:1,
						exit_reviews:[],research_matched:2,research_reviews:[],reviews:[],basis_usd:'150',market_limit:1,minimum_days:7,minimum_signals:25,
						blockers:['unified_proof_required','select_pilot_market','signed_handoff_required'],expansion_cycles:10,
						trial_review:[{strategy:'S00001',asset:'BTC',prior_pct:'25',cap_usd:null,reviewable:true},
							{strategy:'S00002',asset:'ETH',prior_pct:'25',cap_usd:'45',reviewable:true}],
						minimums:[{strategy:'S00001',asset:'BTC',at_ms:admissionTime-10000,status:'higher_trial',first_pct:'50',
							levels:[{pct:'25',units:'0.0001',entry_usd:'8.52',meets_floor:false,within_cap:true},
								{pct:'50',units:'0.0002',entry_usd:'17.04',meets_floor:true,within_cap:true},
								{pct:'75',units:'0.0003',entry_usd:'25.56',meets_floor:true,within_cap:true},
								{pct:'100',units:'0.0004',entry_usd:'34.08',meets_floor:true,within_cap:true}],
							units:'0.0001',entry_usd:'8.52',reference:'85200',old_basis_usd:'40'}]
					},
					positions:partial?null:exposure?[{asset:'SOL',side:'short',entry:'89.19',units:'1.1',value:'97.1',unrealized:'1.009'}]:[],
					orders:exposure?[{asset:'SOL',side:'buy',units:'1.1',limit:'93',trigger:'92',reduce_only:true}]:[],
					fills:['DOGE','XRP','ADA'].map((asset,i)=>({asset,at_ms:at-10000-5000*i,direction:i?'Close Short':'Close Long',
						price:['0.0561','0.8024','0.1541'][i],units:['200','13','80'][i],fee:'0.004531',token:'USDC',realized:'-0.24'}))
				};
				return route.fulfill({json:sample});
			}
			return route.continue();
		});
		await page.goto('/live-trades');
		const desk=page.getByTestId('trading-desk-live');
		const panel=page.getByTestId('pilot-monitor');
		const controls=desk.getByRole('button',{name:'Desk controls'});
		await expect(desk.getByText(/Order submission disabled/)).toBeVisible({timeout:15000});
		await expect(desk.getByTestId('desk-exchange-strip')).toBeHidden();
		await controls.click();
		await expect(panel.getByText('Order submission disabled')).toBeVisible();
		await expect(panel.getByRole('link',{name:/Review shared-pool replays/})).toHaveAttribute('href','/pipeline#live-engine-review');
		await expect(panel.getByText(/1,020.54/)).toBeVisible();
		await controls.click();
		await expect(desk.getByTestId('desk-account')).toContainText('12.87');
		const blotterTabs = desk.getByRole('tablist', { name: 'Blotter' });
		await expect(blotterTabs.getByRole('tab', { name: /^Strategy positions/ })).toHaveAttribute('aria-selected', 'true');
		await blotterTabs.getByRole('tab', { name: /^Strategies/ }).click();
		await expect(desk.getByTestId('desk-rail-item')).toHaveCount(2);
		await expect(desk.getByTestId('desk-chart')).toBeVisible();
		await expect(desk.getByTestId('desk-blotter')).toBeVisible();
		await expect(desk.getByTestId('desk-ticket-review')).toHaveCount(0);
		await expect(desk.getByTestId('desk-chart').locator('canvas').first()).toBeVisible();
		if(process.env.FORVEN_E2E_CAPTURE==='1') await page.screenshot({path:info.outputPath('full.png')});
		await desk.getByTestId('desk-rail-item').filter({hasText:'ETH'}).click();
		await expect(desk.getByTestId('desk-chart')).toContainText('ETH/USDT');
		const tabs=desk.getByRole('tablist',{name:'Strategy panel'});
		await tabs.getByRole('tab',{name:'Strategy'}).click();
		const manager = desk.getByRole('complementary',{name:'Strategy panel'});
		for (const name of ['Why','Performance']) await manager.getByRole('button',{name, exact:true}).click();
		await tabs.getByRole('tab',{name:'Execution'}).click();
		await expect(desk.getByTestId('desk-details')).toContainText('Shared capital');
		// Rechecking the wallet after a tab switch must keep the user's panel.
		const refreshed=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/portfolio/pool/account');
		await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
		await refreshed;
		await expect(tabs.getByRole('tab',{name:'Execution'})).toHaveAttribute('aria-selected','true');
		await expect(desk.getByTestId('desk-chart')).toContainText('ETH/USDT');
		await expect(desk.getByRole('button',{name:/save ceiling|place order|review order|close position/i})).toHaveCount(0);
		const views = desk.getByRole('button', {name:'More views'});
		if (await views.isVisible()) await views.click();
		await desk.getByRole('tablist',{name:'Blotter'}).getByRole('tab',{name:'Risk'}).click();
		await expect(desk.getByTestId('desk-risk')).toContainText('Shared capital');
		await expect(desk).not.toContainText(/draw on slots|Capital slice per strategy|No go-live ceiling/);
		await controls.click();
		await panel.getByRole('button',{name:/Exchange details/}).click();
		const upgrade = panel.getByTestId('pool-upgrade');
		await expect(upgrade).toContainText('2 of 2 prior admissions matched');
		await expect(upgrade).toContainText('2 at 25%');
		await expect(upgrade).toContainText('Verify unified USDC collateral');
		await expect(upgrade).toContainText('10 verified trade cycles');
		const history = upgrade.getByTestId('pool-admission-history');
		await history.locator('summary').click();
		await expect(history).toContainText('1 passed all reviewed tests');
		await expect(history).toContainText('Market regimes');
		await expect(history).toContainText('5 checks');
		await expect(history).toContainText('4 checks');
		await expect(history).toContainText('Walk-forward');
		await expect(history).toContainText('4 paper closes');
		await expect(history).toContainText('2 required closes · 22 days in paper (21 required)');
		await expect(history).toContainText('Earlier checks v10');
		await expect(history).toContainText('25 / 50 / 75% proposed · unsigned');
		await expect(history).toContainText('Evidence needs review');
		await expect(history).toContainText('Current engine v14');
		await history.getByLabel('Filter original results').selectOption('recorded_failure');
		await expect(history).not.toContainText('S00002');
		await expect(history).toContainText('No matched paper closes');
		await history.locator('summary').click();
		sampleDays=19;
		await history.locator('summary').click();
		await expect(history).toContainText('More paper evidence required');
		await history.getByLabel('Filter original results').selectOption('short');
		await expect(history).toContainText('19 days in paper (21 required)');
		await expect(history).not.toContainText('proposed · unsigned');
		await expect(history).not.toContainText('S00001');
		await history.locator('summary').click();
		inconsistent=true;
		await history.locator('summary').click();
		await expect(history).toContainText('Unable to verify');
		await history.locator('summary').click();
		inconsistent=false;
		mismatched=true;
		await history.locator('summary').click();
		await expect(history).toContainText('Unable to verify');
		await expect(history).not.toContainText('S00001');
		await history.locator('summary').click();
		const market = upgrade.getByTestId('pool-market-settings');
		await market.locator('summary').click();
		await expect(market).toContainText('Above pilot limit');
		await expect(market).toContainText('isolated 1×');
		await expect(market).toContainText('Verify 1× isolated margin and stops');
		await expect(market).toContainText('cross 10×');
		await market.locator('summary').click();
		await upgrade.getByText(/previous minimum-size refusals/).click();
		await expect(upgrade.getByText('Higher trial needed · 50%')).toBeVisible();
		await expect(upgrade).toContainText('50% · $17.04');
		await expect(upgrade).toContainText('$8.52');
		await upgrade.getByText(/previous minimum-size refusals/).click();
		await expect(panel.getByText('No open positions')).toBeVisible();
		await expect(panel.getByText('No open orders')).toBeVisible();
		await expect(panel.getByText(/DOGE/).filter({visible:true})).toHaveCount(1);
		await expect(panel.getByText(/0.004531 USDC/).filter({visible:true})).toHaveCount(3);
		await expect(panel.getByRole('button')).toHaveCount(2);
		await expect(page.getByText('Execution status unknown')).toHaveCount(0);
		expect(await panel.evaluate(el=>Math.max(el.scrollWidth-el.clientWidth,el.getBoundingClientRect().right-window.innerWidth))).toBeLessThanOrEqual(1);
		if(process.env.FORVEN_E2E_CAPTURE==='1') await page.screenshot({path:info.outputPath('account.png')});
		await desk.getByRole('tablist',{name:'Blotter'}).getByRole('tab',{name:/^Strategies/}).click();
		partial=true;
		await panel.getByRole('button',{name:'Refresh'}).click();
		await expect(panel.getByText('Position data unavailable')).toBeVisible();
		await expect(panel.getByText('No open positions')).toHaveCount(0);
		await expect(desk).not.toContainText('No open live positions');
		await expect(desk.getByTestId('desk-rail-item')).toHaveCount(2);
		await expect(panel.getByText('No open orders')).toBeVisible();
		partial=false;
		exposure=true;
		await panel.getByRole('button',{name:'Refresh'}).click();
		await expect(panel.getByRole('alert')).toContainText('Exposure detected');
		await controls.click();
		await expect(panel.getByRole('alert')).toContainText('Hyperliquid reports exposure');
		await expect(panel.getByTestId('desk-exchange-strip')).toBeHidden();
		await controls.click();
		await expect(panel.getByRole('alert')).toContainText('Exposure detected');
		await expect(panel.getByText('No open orders')).toHaveCount(0);
		await expect(page.getByTestId('desk-rail-item')).toHaveCount(2);
		if(width===1920){
			// A missing scorecard must not remove verified account figures. A
			// conflicting network must never present its values as mainnet data.
			const reload=()=>page.evaluate(()=>window.dispatchEvent(new Event('forven:reconnected')));
			scoreOutage=true;
			recordedLeg=true;
			await reload();
			await expect(desk.getByText(/Some account or strategy data is unavailable/)).toBeVisible();
			await expect(desk.getByTestId('desk-account')).toContainText('1,020.54');
			await tabs.getByRole('tab',{name:'Position'}).click();
			const card = desk.getByTestId('desk-position-card');
			await expect(card).toContainText('Recorded leg only');
			await expect(card).toContainText('Mark unavailable');
			await expect(card).not.toContainText('+$1.00');
			await expect(card.getByRole('button')).toHaveCount(0);
			await desk.getByRole('tablist',{name:'Blotter'}).getByRole('tab',{name:/Strategy positions/}).click();
			await expect(desk.getByTestId('desk-blotter').getByRole('button',{name:'Close'})).toHaveCount(0);
			network='testnet';
			scoreOutage=false;
			await reload();
			await expect(desk.getByText(/Account metrics hidden/)).toBeVisible();
			await expect(desk.getByTestId('desk-account')).toHaveCount(0);
			await expect(desk.getByTestId('desk-chart')).toContainText('ETH/USDT');
			network='mainnet';
			await reload();
			await expect(desk.getByTestId('desk-account')).toContainText('1,020.54');
		}
		local=false;
		await expect(panel.getByText(/Status unknown/)).toBeVisible({timeout:9000});
		await expect(panel.getByText(/1,020.54/)).toHaveCount(0);
		await expect(desk).toHaveCount(0);
		expect(errors).toEqual([]);
	});
}
