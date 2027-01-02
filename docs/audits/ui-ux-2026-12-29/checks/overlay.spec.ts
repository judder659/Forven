import { test, expect, type Locator, type Page } from 'playwright/test';
import { prepare, record } from './helpers';

async function openHelper(page: Page) {
	await page.getByRole('button', { name: 'Open Forven Helper' }).click();
	// Trial clicks wait for the fly-in animation and never activate the control.
	await page.getByRole('button', { name: 'Close assistant' }).click({ trial: true });
}

async function covered(control: Locator) {
	await expect(control).toBeInViewport({ ratio: 1 });
	return control.evaluate(node => {
		const rect = node.getBoundingClientRect();
		const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
		return !node.contains(hit);
	});
}

test('17a · System health remains usable over the phone helper', async ({ page }) => {
	await prepare(page);
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/data');
	await openHelper(page);
	await page.getByTestId('emergency-halt-btn').click({ trial: true });
	await page.getByTestId('system-health-trigger').click();
	const target = page.getByTestId('system-health-popover').locator('a[href="/diagnostics"]').first();
	await expect(target).toBeVisible();
	const blocked = await covered(target);
	await record('17a', `Health popover Diagnostics link covered = ${blocked}`, blocked, page);
});

test('17b · Docked helper leaves the Settings save bar actionable', async ({ page }) => {
	await prepare(page);
	await page.goto('/settings#backtesting/lab-research');
	await page.locator('input[id="research.auto_search_grid"]').click();
	const save = page.getByRole('button', { name: 'Save all', exact: true });
	const revert = page.getByRole('button', { name: 'Revert all', exact: true });
	for (const button of [save, revert]) await button.click({ trial: true });
	await openHelper(page);
	const saveHidden = await covered(save);
	const revertHidden = await covered(revert);
	await record('17b', `Covered buttons — Save all ${saveHidden}, Revert all ${revertHidden}`,
		saveHidden || revertHidden, page);
});

test.describe('touch notifications', () => {
	test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

	test('17c · An invisible Mute control must not change a preference', async ({ page }) => {
		await prepare(page);
		await page.addInitScript(() => localStorage.setItem('forven.notifications.items_v1', JSON.stringify([{
			id: 'audit', category: 'approval_required', type: 'warning', message: 'Example approval',
			createdAt: Date.now(), duration: 6000, repeat: 1,
		}])));
		let muteRequested = false;
		await page.route('**/api/notifications/preferences', route => {
			if (route.request().method() !== 'PUT') return route.fallback();
			muteRequested = route.request().postDataJSON().updates.popup_approval_required === false;
			return route.fulfill({ json: { popup_approval_required: false } });
		});
		await page.goto('/data');
		await page.getByTestId('notification-center-trigger').tap();
		const row = page.getByTestId('notification-item').filter({ hasText: 'Example approval' });
		await expect(row).toBeVisible();
		const mute = row.getByRole('button', { name: 'Mute', exact: true });
		await expect(mute).toHaveCount(1);
		const opacity = await mute.evaluate(node => Number(getComputedStyle(node).opacity));
		if (!opacity && !(await covered(mute))) {
			const response = page.waitForResponse(r => r.url().endsWith('/api/notifications/preferences')
				&& r.request().method() === 'PUT', { timeout: 1500 }).catch(() => null);
			await mute.tap();
			await response;
		}
		await record('17c', `Initial Mute opacity ${opacity}, intercepted mute request = ${muteRequested}`,
			opacity === 0 && muteRequested, page);
	});
});
