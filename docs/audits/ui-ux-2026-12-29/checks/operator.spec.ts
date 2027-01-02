import { expect, test } from 'playwright/test';
import { snapshot } from '../src/tests/pilotFixture';
import { prepare, record } from './helpers';

test.beforeEach(async ({page}) => { await prepare(page); });

test('01, 02a, 07 · paper stop, shortcut scope and missing journal', async ({page}) => {
	const sessions = ['BTC', 'ETH'].map((id, i) => ({
		id, strategy_id: 'S0000' + (i+1), strategy_name: i ? 'Range breakout' : 'Trend following',
		timeframe: '1h', symbol: id + '/USDT', current_price: 100, status: 'position_open',
		trade_mode: 'both', capital: i ? 9994 : 10030, initial_capital: 10000,
		position: {
			id: id + '-1', symbol: id + '/USDT', size: i ? 1 : 2, side: i ? 'short' : 'long',
			current_price: 100, entry_price: 95, stop_loss_price: i ? 105 : 97,
			take_profit_price: i ? 90 : 108, entry_time: new Date(Date.now()-3600000).toISOString(),
			unrealized_pnl: i ? -5 : 10, position_review: 'a'.repeat(64),
		},
	}));
	await page.routeWebSocket('**/*', () => {});
	await page.route('**/api/paper/sessions**', r => r.fulfill({json: sessions}));
	let failedReads = 0;
	await page.route('**/api/trading/journal**', r => {
		failedReads++;
		return r.fulfill({status: 503, json: {detail:'Offline journal fixture'}});
	});
	await page.goto('/paper-trades?select=BTC');
	const desk = page.getByTestId('trading-desk-paper');
	const card = desk.getByTestId('desk-position-card');
	await expect(card).toContainText('+$4.00');
	await card.getByText('Edit exits').click();
	await card.getByLabel('Stop',{exact:true}).fill('98');
	await card.getByRole('button',{name:'Move',exact:true}).click();
	const dialog = page.getByTestId('desk-confirm');
	await expect(dialog).toContainText('98');
	const review = (await dialog.innerText()).replaceAll('\n', ' ');
	await record('01', review, /[−-]\$6\.00/.test(review), page);
	await page.keyboard.press('Escape');
	await expect(dialog).toBeHidden();
	await expect.poll(() => failedReads).toBeGreaterThan(0);
	await desk.getByRole('tablist',{name:'Strategy panel'}).getByRole('tab',{name:'Strategy',exact:true}).click();
	const why = page.getByTestId('desk-why');
	await expect(why).toBeVisible();
	const lines = (await why.innerText()).split('\n').filter(s => /refusal|scanner|schedule|journal/i.test(s));
	await record('07', 'Journal 503. ' + lines.join(' / '), lines.some(s => s.includes('No refusals in the last 30 days')), page);
	const link = page.getByRole('link',{name:'Dashboard',exact:true});
	await link.focus();
	await expect(link).toBeFocused();
	const before = new URL(page.url()).searchParams.get('select');
	expect(before).toBe('BTC');
	await page.keyboard.press('ArrowDown');
	await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
	const after = new URL(page.url()).searchParams.get('select');
	await record('02a', 'Arrow Down on Dashboard link. ' + before + ' → ' + after, after !== before, page);
});

test('02b · reset dialog contains focus and handles Escape', async ({page}) => {
	await page.goto('/settings');
	await page.getByText('Danger zone',{exact:true}).filter({visible:true}).first().click();
	await page.getByRole('button',{name:/Wipe & factory reset/}).click();
	const dialog = page.getByRole('dialog',{name:/Confirm factory reset/});
	await expect(dialog).toBeVisible();
	await page.keyboard.press('Shift+Tab');
	const inside = await dialog.evaluate(el => el.contains(document.activeElement));
	const focus = await page.evaluate(() => document.activeElement?.id || document.activeElement?.tagName);
	await page.keyboard.press('Escape');
	const open = await dialog.isVisible();
	await record('02b', 'Shift+Tab focused ' + focus + '. In dialog ' + inside + '. Open after Escape ' + open, !inside || open, page);
});

test('03 · first page versus all filtered strategies', async ({page}) => {
	const rows = Array.from({length:101}, (_,i) => ({
		id: 'S' + String(i+1).padStart(5,'0'), name:'Sample '+i, status:'quick_screen',
		stage:'quick_screen', symbol:'BTC/USDT', timeframe:'1h', created_at:new Date().toISOString(),
	}));
	await page.route(url => url.pathname.endsWith('/strategies') && url.searchParams.get('status') === 'quick_screen',
		r => r.fulfill({json:rows}));
	await page.goto('/lab');
	await expect(page.locator('tbody tr')).toHaveCount(100);
	await page.locator('thead input[type=checkbox]').first().check();
	const selected = await page.getByText(/\d+ selected/).first().innerText();
	await record('03', '100 page rows, ' + selected, !/100 selected/.test(selected), page);
	await page.getByRole('button',{name:'Select all 101 matching'}).click();
	await expect(page.getByText(/101 selected/)).toContainText('1 off this page');
	await page.getByRole('button',{name:'Delete', exact:true}).click();
	const review = page.getByRole('dialog',{name:/Delete permanently/});
	await expect(review).toContainText('S00101');
	await review.getByRole('button',{name:'Cancel'}).click();
	await expect(review).toBeHidden();
});

test('04 · failed run filter and single resume review', async ({page}) => {
	let attempts = 0;
	await page.route('**/api/agent-tasks/*/resume', r => {
		attempts++;
		return r.fulfill({status:503,json:{detail:'Intercepted'}});
	});
	await page.route('**/api/pipeline/task-containers**', r => {
		if (new URL(r.request().url()).searchParams.get('status')?.includes('failed')) {
			return r.fulfill({status:503,json:{detail:'Fixture offline'}});
		}
		return r.fulfill({json:{tasks:[{id:9876,display_id:'T09876',title:'Sample blocked task',
			agent_id:'brain',type:'test',status:'blocked',error:'Missing data',created_at:new Date().toISOString()}]}});
	});
	await page.goto('/agents?tab=tasks&status=blocked');
	const row = page.getByTestId('agents-run-row').filter({hasText:'T09876'});
	await expect(row).toBeVisible();
	await page.getByRole('group',{name:'Run status'}).getByRole('button',{name:/^Failed/}).click();
	await expect(page.getByText(/Fixture offline/).first()).toBeVisible();
	const button = row.getByRole('button',{name:'Resume',exact:true});
	const staleAction = await button.isVisible() && await button.isEnabled();
	await record('04a', 'Blocked row can resume under failed filter = ' + staleAction, staleAction, page);
	if (!staleAction) await page.getByRole('group',{name:'Run status'}).getByRole('button',{name:/^Blocked/}).click();
	await button.click();
	await expect.poll(async () => attempts > 0 || await page.getByRole('dialog').isVisible()).toBeTruthy();
	await record('04b', 'Intercepted resume requests after one click = ' + attempts, attempts > 0);
	const review = page.getByRole('dialog',{name:/Resume 1/});
	await expect(review).toContainText('T09876');
	await expect(review).toContainText('Missing data');
	await expect(review).toContainText('model spend');
	await review.getByRole('button',{name:'Cancel'}).click();
	expect(attempts).toBe(0);
	await button.click();
	await review.getByTestId('desk-confirm-go').click();
	await expect(page.getByTestId('agents-runs').getByRole('alert')).toContainText('Intercepted');
	expect(attempts).toBe(1);
});

test('05 · fleet and heartbeat disagree about one armed bot', async ({page}) => {
	await page.route('**/api/dashboard/live-fleet', async route => {
		const response = await route.fetch();
		return route.fulfill({response, json:{...await response.json(), live_bots_armed:1}});
	});
	await page.goto('/');
	await expect(page.getByTestId('live-status-bar')).toContainText(/Counts disagree/);
	const strip = page.getByTestId('global-control-strip');
	await expect(strip).not.toContainText(/Network unknown|Checking execution|Mode unknown/i);
	const label = await strip.innerText();
	await record('05', 'Fleet reports 1 armed bot. Header ' + label.replaceAll('\n',' '), /paper ·/i.test(label), page);
});

test('06 · paper halt wording', async ({page}) => {
	await page.goto('/risk?scope=paper');
	await expect(page.getByText('Sandbox Balance',{exact:true})).toBeVisible();
	const limits = page.getByRole('region',{name:'Account limits'});
	await limits.scrollIntoViewIfNeeded();
	const wrong = /Live account halts pause paper trading too/i.test(await limits.innerText());
	await record('06', 'Risk says live account halts pause paper trading = ' + wrong, wrong, page);
});

for (const stale of [true,false]) {
	test('19 · shared portfolio ' + (stale ? 'stale observation' : 'stress caption'), async ({page}) => {
		await page.route('**/api/portfolio/pool/status', route => {
			const state = snapshot(Date.now());
			if (stale) {
				Object.assign(state.current!,{legs:[],checks:[],equity:null,available:null,
					blockers:['account_observation_stale','protection_unknown'],observation_ms:Date.now()-60000});
				Object.assign(state.current!.markets[0],{long:'0',short:'0',venue:null,stress:null,covered:false});
			}
			return route.fulfill({json:state});
		});
		await page.goto('/risk?scope=live');
		const section = page.getByRole('region',{name:'Risk by asset'});
		await expect(page.locator('main')).toContainText('Shared capital');
		await expect(section).toBeVisible();
		const summary = (await section.innerText()).replaceAll('\n',' ');
		await record(stale ? '19a' : '19b', summary, (stale ? /account is flat/i : /total at stops/i).test(summary), page);
	});
}

test('11b · return from a neighbor to the original filtered page and focused row', async ({page}) => {
	const rows = Array.from({length:102}, (_,i) => ({
		id:'S' + String(i+1).padStart(5,'0'), name:'Sample '+i, status:'quick_screen',
		stage:'quick_screen', symbol:'BTC/USDT', timeframe:'1h', created_at:'2026-01-01T00:00:00Z',
	}));
	await page.route(url => url.pathname.endsWith('/strategies') && url.searchParams.get('status') === 'quick_screen',
		r => r.fulfill({json:rows}));
	await page.route('**/api/strategies/*/container?*', r => {
		const id = new URL(r.request().url()).pathname.split('/').at(-2);
		return r.fulfill({json:{strategy:rows.find(row => row.id === id),configuration:{},history:{},execution:{},events:[]}});
	});
	await page.goto('/lab');
	const search = page.getByLabel('Search strategies');
	await search.fill('Sample');
	await page.getByLabel('Next page',{exact:true}).click();
	const last = page.locator('[data-strategy-id="S00102"]');
	await last.getByRole('checkbox').check();
	const link = last.getByRole('link').first();
	await link.click();
	await page.getByTestId('forge-nav-prev').click();
	await expect(page).toHaveURL(/strategy\/S00101/);
	await page.getByTestId('strategy-back').click();
	await expect(search).toHaveValue('Sample');
	await expect(link).toBeFocused();
	const selected = await last.getByRole('checkbox').isChecked();
	await record('11b', 'Returned to S00102 on page two. Still selected = ' + selected, selected, page);
});
