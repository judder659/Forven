import { expect, type Page } from 'playwright/test';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';

export async function prepare(page: Page, setupComplete = true): Promise<void> {
	const response = await page.request.get('/api/settings');
	expect(response.ok()).toBeTruthy();
	const settings = await response.json();
	expect(settings.trading_mode).toBe('paper');
	expect(settings.mainnet_armed).toBe(false);
	await page.addInitScript(() => {
		localStorage.setItem('forven.risk_disclaimer.ack', '1');
		sessionStorage.setItem('forven.agent_provider_banner.dismissed', '1');
	});
	await page.route('**/*', async route => {
		const req = route.request();
		const url = new URL(req.url());
		if (![process.env.FORVEN_CORS_ORIGINS, process.env.FORVEN_API_ORIGIN].includes(url.origin)) {
			return route.abort();
		}
		if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method())) {
			return route.fulfill({status: 503, json: {detail: 'Write intercepted by UI review'}});
		}
		if (url.pathname === '/api/settings' && setupComplete) {
			return route.fulfill({json: {...settings, setup_wizard_completed_at: '2026-01-01'}});
		}
		return route.continue();
	});
}

export async function record(id: string, observed: string, reproduced: boolean, page?: Page): Promise<void> {
	const dir = process.env.UX_RESULTS!;
	if (page) await page.screenshot({path: join(dir, id + '.png'), animations: 'disabled'});
	await writeFile(join(dir, 'check-' + id + '.json'), JSON.stringify({id, observed, reproduced}, null, 2) + '\n');
}
