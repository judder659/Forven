import { expect, test, type Page } from 'playwright/test';
import type { ProprMirror, ProprOverview, ProprScorecard, ProprStatus } from '../src/lib/api/propr';

const at = '2026-01-12T14:35:00Z';
const status: ProprStatus = {
	enabled: true, background_scorecard: true, api_key_configured: true, environment_key: false,
	credential_revision: 'fixture', allow_live: false, connected: false,
};
const mirror: ProprMirror = {
	enabled: false, mode: 'manual', strategies: { S00001: at },
	candidates: [
		{ id: 'S00001', name: 'Harbour trend', stage: 'paper', timeframe: '4h' },
		{ id: 'S00002', name: 'Coastal reversal', stage: 'paper', timeframe: '1h' },
	],
	state: {
		t1: { status: 'closed', strategy: 'S00001', source_execution_type: 'paper', asset: 'ETH',
			direction: 'long', quantity: 1, entry_price: 3100, exit_price: 3145, closed_at: at },
	},
	halt: {
		checked_at: at, equity: 10125, starting_balance: 10000, day_start_equity: 10150,
		daily_loss: 25, daily_loss_limit_usd: 500, daily_halt_at_usd: 450,
		drawdown_used: 125, drawdown_allowance_usd: 1000, drawdown_recovery_at_usd: 700,
		drawdown_hard_stop_at_usd: 900, profit_target_usd: 1000, profit_progress_usd: 125,
	},
	capital_slice: { roster_size: 1, slice_usd: 10125, risk_pct: 1, risk_usd_per_trade: 101.25 },
};
const overview: ProprOverview = {
	status: { ...status, connected: true, account_id: 'fixture-1234', account_type: 'funded',
		account_value: 10125, orders_allowed: false, closes_allowed: true },
	positions: [{ asset: 'BTC', szi: '-0.025', entryPrice: 70500, markPrice: 70400, unrealizedPnl: 2.5 }],
	orders: [{ asset: 'BTC', orderId: 'stop-1', status: 'open', type: 'stop_market', side: 'buy',
		quantity: 0.025, triggerPrice: 71500, reduceOnly: true }],
	trades: null, attempts: [], challenges: [], errors: { trades: 'private venue detail' },
};
const card: ProprScorecard = {
	generated_at: at, ledger_refreshed_at: at, ledger_errors: { trades: 'private ledger detail' },
	inactive_roster: [], trades: [],
	strategies: [{
		strategy_id: 'S00001', name: 'Harbour trend', stage: 'paper', timeframe: '4h',
		on_roster: true, joined_at: at, health: { level: 'info', label: 'Early results', detail: 'One fill measured.' },
		mirror: { trades: 1, closed: 1, wins: 1, pnl_usd: 42, fees_usd: 3, sum_r: 1, mean_r: 1, avg_entry_slippage_bps: 1.2 },
		forward: { trades: 1, with_r: 1, wins: 1, sum_r: 1, mean_r: 1, missed: 0, missed_reasons: {} },
	}],
	account: { starting_balance: 10000, equity: 10125, change_usd: 125, trading_net_usd: 42, other_usd: 83,
		unattributed: { realized_usd: 0, fees_usd: 0, positions: 0 } },
	fidelity: { trades: 1, source_sum_r: 1, mirror_sum_r: 1 },
	track_record: { mode: 'manual', min_trades: 10, strategies: [] },
};

async function fits(page: Page) {
	// The page lives in its own scroller. A wide table may scroll locally.
	await expect.poll(() => page.getByTestId('propr-page').evaluate(el =>
		[el, el.parentElement!, document.documentElement].every(node => node.scrollWidth <= node.clientWidth + 1)
	)).toBe(true);
}

for (const viewport of [{ width: 1440, height: 960 }, { width: 390, height: 844 }]) {
	test(`Propr remains usable during a delayed scorecard at ${viewport.width}px`, async ({ page }) => {
		await page.setViewportSize(viewport);
		const problems: string[] = [];
		page.on('pageerror', error => problems.push(error.message));
		page.on('console', entry => { if (entry.type() === 'error') problems.push(entry.text()); });
		let release!: () => void;
		const waitForView = new Promise<void>(resolve => { release = resolve; });
		let builds = 0, venueReads = 0;
		let finished = false;
		// Leave access, the shell and all non-Propr reads on the isolated API.
		// No request in this journey may change setup, credentials, orders or the roster.
		await page.route(url => url.pathname.startsWith('/api/'), async route => {
			const request = route.request();
			const { pathname, searchParams } = new URL(request.url());
			if (request.method() === 'GET') {
				if (!pathname.startsWith('/api/propr/')) return route.continue();
				if (pathname === '/api/propr/status' && searchParams.get('remote') === 'false') return route.fulfill({ json: status });
				if (pathname === '/api/propr/mirror') return route.fulfill({ json: mirror });
				if (pathname === '/api/propr/overview') return route.fulfill({ json: ++venueReads === 1 ? overview :
					{ ...overview, errors: {}, trades: [{ asset: 'SHIB', quantity: 2000, side: 'buy', price: 0.00000125, executedAt: at }] } });
				if (pathname === '/api/propr/scorecard' && searchParams.get('background') === 'true'
					&& searchParams.get('include_track_record') === 'false') {
					if (++builds === 1) await waitForView;
					return finished ? route.fulfill({ json: card }) : route.fulfill({ json: { pending: true } });
				}
			}
			problems.push(`${request.method()} ${pathname}`);
			await route.abort();
		});

		const root = page.getByTestId('propr-page');
		const tab = (name: RegExp) => root.getByRole('navigation', { name: 'Propr views' }).getByRole('button', { name });
		const button = (name: string) => root.getByRole('button', { name, exact: true });
		try {
			await page.goto('/propr');
			await page.getByRole('button', { name: 'Close setup guide' }).click({ timeout: 15_000 });
			await expect(root.getByText('Real account · funded')).toBeVisible();
			await expect(root.getByRole('heading', { name: 'Challenge limits' })).toBeVisible();
			await expect.poll(() => builds).toBe(1);
			// The first scorecard request is still in flight. No timing assertion is needed.
			await tab(/^Connection/).click();
			await expect(root.getByLabel('Replacement API key')).toHaveValue('');
			await expect(button('Replace key')).toBeDisabled();
			await expect(root.getByText('Blocked', { exact: true })).toBeVisible();
			await expect(root.getByText('Allowed', { exact: true })).toBeVisible();
			await button('Test connection').scrollIntoViewIfNeeded();
			await expect(button('Test connection')).toBeInViewport({ ratio: 1 });
			await fits(page);
			release();
			await tab(/^Strategy mirror/).click();
			await expect(root.getByText(/Building performance from venue fills/)).toBeVisible();
			await expect(button('Enable mirror')).toBeDisabled();
			await expect(button('Run now')).toBeDisabled();
			const find = root.getByRole('searchbox', { name: 'Find roster strategies' });
			await find.fill('coastal');
			await expect(root.getByRole('checkbox', { name: /Coastal reversal/ })).toBeVisible();
			await expect(root.getByRole('checkbox', { name: /Harbour trend/ })).toHaveCount(0);
			await find.clear();
			await expect(root.getByRole('checkbox', { name: /Harbour trend/ })).toBeChecked();
			await root.getByRole('checkbox', { name: /Coastal reversal/ }).scrollIntoViewIfNeeded();
			await fits(page);

			await tab(/^Positions & orders/).click();
			await expect(button('Retry recent trades')).toBeVisible();
			await expect(root).not.toContainText('private venue detail');
			await button('Close position').click();
			await expect(page.getByRole('dialog', { name: 'Close BTC short?' })).toBeVisible();
			await page.keyboard.press('Escape');
			await button('Cancel order').click();
			await expect(page.getByRole('dialog')).toContainText('stop-1');
			await page.keyboard.press('Escape');
			await button('Retry recent trades').click();
			await expect(root.getByText('0.00000125')).toBeVisible();
			await fits(page);

			await tab(/^Performance/).click();
			await expect(root.getByText(/Building performance from venue fills/)).toBeVisible();
			await fits(page);
			finished = true;
			await expect(root.getByRole('link', { name: 'Harbour trend' })).toHaveAttribute('href', '/lab/strategy/S00001', { timeout: 12_000 });
			await expect(button('Retry performance')).toBeVisible();
			await expect(root).not.toContainText('private ledger detail');
			const search = root.getByRole('searchbox', { name: 'Search strategy performance' });
			await search.fill('harbour');
			await root.getByRole('link', { name: 'Harbour trend' }).scrollIntoViewIfNeeded();
			await expect(root.getByRole('link', { name: 'Harbour trend' })).toBeInViewport();
			await fits(page);
			expect(venueReads).toBe(2);
			expect(problems).toEqual([]);
		} finally {
			release();
			await page.unrouteAll({ behavior: 'wait' });
		}
	});
}

test('reviews an exit on a disabled mirror without enabling entries on mobile', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	const account = { account_id: 'fixture-1234', attempt_id: 'attempt-1' };
	const sent: unknown[] = [];
	const problems: string[] = [];
	page.on('pageerror', error => problems.push(error.message));
	let settled = false;
	// Only this intercepted, reviewed exit is expected. No write reaches a backend.
	await page.route(url => url.pathname.startsWith('/api/'), async route => {
		const request = route.request();
		const { pathname } = new URL(request.url());
		if (request.method() === 'GET') {
			if (!pathname.startsWith('/api/propr/')) return route.continue();
			if (pathname === '/api/propr/status') return route.fulfill({ json: status });
			if (pathname === '/api/propr/mirror') return route.fulfill({ json: {
				...mirror, ...account, revision: 'roster-1', has_outstanding: !settled,
				state: settled ? {} : { open1: {
					...account, asset: 'BTC', status: 'open', quantity: 0.025,
					protection_warning: 'The venue stop is no longer active. Check protection at Propr.'
				} }
			} });
			if (pathname === '/api/propr/overview') return route.fulfill({ json: {
				...overview, status: { ...overview.status, ...account }, attempts: [], orders: [], trades: [], errors: {},
				positions: settled ? [] : overview.positions
			} });
			if (pathname === '/api/propr/scorecard') return route.fulfill({ json: { ...card, ...account, ledger_errors: {} } });
		} else if (request.method() === 'POST' && pathname === '/api/propr/mirror/tick') {
			sent.push(request.postDataJSON());
			settled = true;
			return route.fulfill({ json: { ok: true, result: { closed: 1 }, report: {
				outcome: 'ok', message: 'Exit checks completed.', reasons: [], counts: { closed: 1 }, exits_only: true
			} } });
		}
		problems.push(request.method() + ' ' + pathname);
		await route.abort();
	});
	const root = page.getByTestId('propr-page');
	const button = (name: string) => root.getByRole('button', { name, exact: true });
	try {
		await page.goto('/propr');
		await page.getByRole('button', { name: 'Close setup guide' }).click({ timeout: 15_000 });
		await expect(root.getByText(/BTC · open1 · The venue stop/)).toBeVisible();
		await button('Review exits').click();
		await expect(button('Enable mirror')).toBeDisabled();
		await expect(button('Run now')).toBeDisabled();
		await button('Check exits only').click();
		await expect(page.getByRole('dialog')).toContainText('mirror stays off');
		await page.keyboard.press('Escape');
		expect(sent).toEqual([]);
		await button('Check exits only').click();
		await page.getByTestId('confirm-dialog-go').click();
		await expect(root.getByText(/Exit checks completed.*1 closed/)).toBeVisible();
		await expect(button('Check exits only')).toHaveCount(0);
		await expect(root.getByText(/Mirror off · 1 selected/)).toBeVisible();
		await fits(page);
		expect(sent).toEqual([{
			exits_only: true, revision: 'roster-1', review: { ...account, credential_revision: 'fixture' }
		}]);
		expect(problems).toEqual([]);
	} finally {
		await page.unrouteAll({ behavior: 'wait' });
	}
});
