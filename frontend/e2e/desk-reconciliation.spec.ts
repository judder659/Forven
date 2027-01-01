import { expect, test, type Page } from 'playwright/test';

async function positionFixture(page: Page, state: 'open' | 'pending' | 'missing' | 'stale') {
	const account = { network: 'testnet', account_scope: 'a'.repeat(64) };
	const requests: string[] = [];
	let closing = false;
	const mark = state === 'missing' ? null : 150;
	const snapshot = () => {
		const flags = {
			pending_close_reconcile: closing, pending_open_reconcile: state === 'pending',
			warning: closing ? 'Exit pending. Verify all orders at the venue.' :
				state === 'pending' ? 'Entry not confirmed. Check the venue before retrying.' : null,
		};
		return {
			id: 'session-a', strategy_id: 'S00001', strategy_name: 'Alpha', timeframe: '1h',
			symbol: 'BTC/USDT', current_price: mark, status: 'position_open', trade_mode: 'both',
			capital: 1000, account_scope: account.account_scope, account_network: 'testnet', ...flags,
			position: {
				id: 'entry', side: 'long', symbol: 'BTC/USDT', entry_price: 100, size: 1, current_price: mark,
				entry_time: '2026-01-01T00:00:00Z', unrealized_pnl: mark !== null && state !== 'pending' ? 50 : null,
				unrealized_pnl_pct: mark !== null && state !== 'pending' ? 50 : null, entry_fill_unconfirmed: state === 'pending',
				position_review: (closing ? 'd' : 'c').repeat(64), stop_loss_price: 99, ...flags,
			},
		};
	};
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await page.routeWebSocket('**/*', () => {});
	await page.route(url => url.pathname.startsWith('/api/'), r => {
		const req = r.request();
		const path = new URL(req.url()).pathname;
		if (req.method() !== 'GET') {
			requests.push(path);
			closing = true;
			return r.fulfill({ json: snapshot() });
		}
		if (path === '/api/settings') return r.fulfill({ json: { setup_wizard_completed_at: '2026-01-01' } });
		if (path === '/api/dashboard') {
			const prices = mark === null ? {} : { BTC: mark };
			const prices_as_of = (Date.now() - (state === 'stale' ? 180_000 : 0)) / 1000;
			return r.fulfill({ json: { account, prices, prices_as_of } });
		}
		if (path === '/api/risk') return r.fulfill({ json: {} });
		if (path === '/api/paper/sessions') return r.fulfill({ json: [snapshot()] });
		return r.fallback();
	});
	await page.goto('/live-trades?select=S00001');
	await expect(page.getByTestId('desk-status')).toContainText(/testnet/i);
	return requests;
}

test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'wait' }); });

test('a pending close cannot claim a successful fill or submit a second order', async ({ page }) => {
	const requests = await positionFixture(page, 'open');
	const card = page.getByTestId('desk-position-card');
	await card.getByRole('button', { name: 'Close', exact: true }).click();
	await page.getByTestId('desk-confirm-go').click();
	await expect(page.getByTestId('desk-reconciliation')).toContainText('Verify all orders at the venue.');
	await expect(page.getByText('Closed Long', { exact: false })).toHaveCount(0);
	await expect(page.getByTestId('desk-rail-item')).toContainText('Exit pending');
	await expect(card.getByRole('button', { name: 'Flip' })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Close', exact: true })).toHaveCount(0);
	expect(requests).toEqual(['/api/paper/sessions/session-a/close-position']);
});

for (const state of ['pending', 'missing', 'stale'] as const) {
	test('a ' + state + ' position quote cannot invent P&L or prevent a protective exit review', async ({ page }) => {
		await page.setViewportSize({ width: 390, height: 844 });
		const errors: string[] = [];
		page.on('pageerror', err => errors.push(err.message));
		const requests = await positionFixture(page, state);
		const card = page.getByTestId('desk-position-card');
		await expect(card).toContainText(state === 'pending' ? 'Entry not confirmed' : 'Mark unavailable');
		await expect(card).not.toContainText('resting on Hyperliquid');
		await expect(page.getByTestId('desk-rail-open')).toHaveText('—');
		await expect(page.getByTestId('desk-ticket-review')).toHaveCount(0);
		await expect(page.getByTestId('desk-account')).not.toContainText('+$50.00');
		await card.getByRole('button', { name: 'Close', exact: true }).click();
		const dialog = page.getByTestId('desk-confirm');
		await expect(dialog).toContainText('reduce-only');
		await expect(dialog).toContainText('Unavailable');
		await dialog.getByRole('button', { name: 'Cancel' }).click();
		expect(requests).toEqual([]);
		expect(errors).toEqual([]);
	});
}
