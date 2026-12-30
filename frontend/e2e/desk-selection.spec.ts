import { expect, test } from 'playwright/test';

// Exercise the real access and allocator handshake before simulating offline Desk data.
// Vite also serves /src/lib/api/*.ts, which must never be intercepted here.
const isApiRequest = (url: URL) => url.pathname.startsWith('/api/') && !['/api/health/access', '/api/portfolio/pool/status'].includes(url.pathname);
test.beforeEach(async ({ page }) => {
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
});
test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'wait' }); });

for (const mode of ['paper', 'live']) {
	test(`${mode} desk never silently replaces the strategy in a trade link`, async ({ page }) => {
		const other = {
			id: 'session-b', strategy_id: 'S00002', strategy_name: 'Beta', timeframe: '1h',
			symbol: 'BTC/USDT', current_price: 101, status: 'watching', trade_mode: 'both', capital: 1000
		};
		let choices = [other];
		const writes: string[] = [];
		await page.routeWebSocket('**/*', () => {});
		await page.route(isApiRequest, route => {
			const request = route.request();
			const path = new URL(request.url()).pathname;
			if (request.method() !== 'GET') writes.push(path);
			if (path === '/api/settings') return route.fulfill({ json: { setup_wizard_completed_at: '2026-01-01' } });
			if (path === '/api/paper/sessions') return route.fulfill({ json: choices });
			return route.fulfill({ status: 503, json: { detail: 'Offline test' } });
		});

		// Vite serves the HTML shell before it compiles the first route. Verify
		// the desk actually fetched the fixture before checking its response.
		const sessions = page.waitForResponse(response =>
			response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/paper/sessions'
		);
		await page.goto(`/${mode}-trades?select=S00001&keep=1#chart`);
		expect((await sessions).status()).toBe(200);
		const notice = page.getByTestId('desk-target-unavailable');
		const row = page.getByTestId('desk-rail-item');
		await expect(notice).toContainText('S00001');
		// A failed account or scorecard request must never append the controls after the footer.
		const desk = page.getByTestId(`trading-desk-${mode}`);
		const controls = desk.getByRole('button', { name: 'Desk controls' });
		const footer = desk.locator('footer').last();
		const footerIsLast = () => footer.evaluate(el =>
			Math.abs(el.parentElement!.getBoundingClientRect().bottom - el.getBoundingClientRect().bottom) < 1);
		await expect.poll(footerIsLast).toBe(true);
		for (const expanded of [true, false]) {
			await controls.click();
			await expect(controls).toHaveAttribute('aria-expanded', String(expanded));
			await expect(desk.getByText('Risk settings →')).toBeVisible({ visible: expanded });
			await expect.poll(footerIsLast).toBe(true);
		}
		await expect(notice.getByRole('link')).toHaveAttribute('href', '/all-trades');
		await expect(row).toHaveAttribute('aria-pressed', 'false');
		await expect(page.getByTestId('desk-ticket-review')).toHaveCount(0);
		expect(new URL(page.url()).searchParams.get('select')).toBe('S00001');
		await page.reload();
		await expect(notice).toBeVisible();
		await row.click();
		await expect(row).toHaveAttribute('aria-pressed', 'true');
		await expect(page).toHaveURL(new RegExp('/' + mode + '-trades[?]select=session-b&keep=1&deskStrategy=S00002#chart$'));
		await expect(notice).toHaveCount(0);
		await page.reload();
		await expect(row).toHaveAttribute('aria-pressed', 'true');
		await page.goBack();
		await expect(notice).toContainText('S00001');
		await expect(row).toHaveAttribute('aria-pressed', 'false');
		await page.goForward();
		await expect(row).toHaveAttribute('aria-pressed', 'true');
		choices = [{ ...other, id: 'session-c' }];
		await page.reload();
		await expect(notice).toContainText('session-b');
		await expect(row).toHaveAttribute('aria-pressed', 'false');
		await expect(page.getByTestId('desk-ticket-review')).toHaveCount(0);
		expect(writes).toEqual([]);
	});
}

for (const mode of ['paper', 'live']) {
	test(`${mode} desk discards stale reviews and never resubmits on a conflict`, async ({ page }) => {
		const scope = 'a'.repeat(64);
		const newScope = 'b'.repeat(64);
		const firstReview = 'c'.repeat(64);
		const nextReview = 'd'.repeat(64);
		let changed = false;
		let sessionNetwork: string | undefined;
		const writes: { path: string; account: string; review: string }[] = [];
		await page.routeWebSocket('**/*', () => {});
		await page.route(isApiRequest, route => {
			const request = route.request();
			const path = new URL(request.url()).pathname;
			const account = mode === 'live' && changed ? newScope : scope;
			if (request.method() !== 'GET') {
				const headers = request.headers();
				writes.push({ path, account: headers['x-forven-account-scope'], review: headers['x-forven-position-review'] });
				return route.fulfill({ status: 409, json: { detail: 'The position changed. Refresh and review the action again.' } });
			}
			if (path === '/api/settings') return route.fulfill({ json: { setup_wizard_completed_at: '2026-01-01' } });
			if (path === '/api/dashboard') return route.fulfill({ json: { account: { network: 'testnet', account_scope: account } } });
			if (path === '/api/risk') return route.fulfill({ json: {} });
			if (path === '/api/paper/sessions') return route.fulfill({ json: [{
				id: 'session-a', strategy_id: 'S00001', strategy_name: 'Alpha', timeframe: '1h',
				symbol: 'BTC/USDT', current_price: 101, status: 'position_open', trade_mode: 'both',
				capital: 1000, account_scope: account, account_network: sessionNetwork,
				position: {
					id: 'open', side: 'long', symbol: 'BTC/USDT', entry_price: 100, size: 1, current_price: 101,
					entry_time: '2026-01-01T00:00:00Z', unrealized_pnl: 1, unrealized_pnl_pct: 1,
					position_review: mode === 'paper' && changed ? nextReview : firstReview
				}
			}] });
			return route.fulfill({ status: 503, json: { detail: 'Offline fixture' } });
		});

		await page.goto(`/${mode}-trades?select=S00001`);
		const close = page.getByTestId('desk-position-card').getByRole('button', { name: 'Close', exact: true });
		const dialog = page.getByTestId('desk-confirm');
		if (mode === 'live') {
			await expect(page.getByTestId('desk-status')).toContainText(/testnet/i);
			await page.getByTestId('desk-blotter').getByRole('tab', { name: /^Positions/ }).click();
		}
		await close.click();
		await expect(dialog).toBeVisible();
		const cancel = dialog.getByRole('button', { name: 'Cancel' });
		const confirm = page.getByTestId('desk-confirm-go');
		await expect(cancel).toBeFocused();
		// Reflow of a 390 × 844 phone at 200% page zoom. The floating Helper
		// can cover the edge of Confirm even if the button center is clear.
		const original = page.viewportSize()!;
		await page.setViewportSize({ width: 195, height: 422 });
		await expect.poll(() => dialog.evaluate(el => {
			const actions = Array.from(el.querySelectorAll('button'));
			return el.scrollWidth <= el.clientWidth && actions.length === 2 && actions.every(button => {
				const b = button.getBoundingClientRect();
				return [0.1, 0.5, 0.9].every(fraction =>
					button.contains(document.elementFromPoint(b.left + b.width * fraction, b.top + b.height / 2))
				);
			}) && Array.from(el.querySelectorAll('span + span')).every(value => {
				const key = value.previousElementSibling!.getBoundingClientRect();
				const text = value.getBoundingClientRect();
				return key.bottom <= text.top || key.right <= text.left;
			});
		})).toBe(true);
		await page.setViewportSize(original);
		await page.keyboard.press('Shift+Tab');
		await expect(confirm).toBeFocused();
		await page.keyboard.press('Tab');
		await expect(cancel).toBeFocused();
		await page.keyboard.press('Escape');
		await expect(close).toBeFocused();
		await close.press('Enter');
		await expect(cancel).toBeFocused();
		if (mode === 'live') {
			// Keep the wallet, position and dashboard identical. Only the session network changes.
			const blotterClose = page.getByTestId('desk-positions').getByRole('button', { name: 'Close', exact: true });
			sessionNetwork = 'mainnet';
			await page.evaluate(() => window.dispatchEvent(new Event('forven:reconnected')));
			await expect(dialog).toHaveCount(0);
			await expect(page.getByText(/report different networks/)).toBeVisible();
			await expect(close).toBeDisabled();
			await expect(blotterClose).toBeDisabled();
			await expect(page.getByTestId('desk-position-card').locator('button:enabled, input:enabled')).toHaveCount(0);
			expect(writes).toEqual([]);
			sessionNetwork = 'testnet';
			await page.evaluate(() => window.dispatchEvent(new Event('forven:reconnected')));
			await expect(close).toBeEnabled();
			await expect(blotterClose).toBeEnabled();
			await expect(dialog).toHaveCount(0);
			await close.press('Enter');
			await expect(cancel).toBeFocused();
		}
		changed = true;
		await page.evaluate(() => window.dispatchEvent(new Event('forven:reconnected')));
		await expect(dialog).toHaveCount(0);
		await expect(page.getByText(/Review it again before confirming/)).toBeVisible();
		await expect(close).not.toBeFocused();
		if (mode === 'live') await expect(page.getByText(/Waiting for the strategy and dashboard/)).toHaveCount(0);
		expect(writes).toEqual([]);
		await close.click();
		await page.getByTestId('desk-confirm-go').click();
		await expect(page.getByText(/Close failed.*The position changed/)).toBeVisible();
		await expect(dialog).toHaveCount(0);
		expect(writes).toEqual([{
			path: '/api/paper/sessions/session-a/close-position',
			account: mode === 'live' ? newScope : 'paper',
			review: mode === 'live' ? firstReview : nextReview
		}]);
	});
}
