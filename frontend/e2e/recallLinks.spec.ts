import { expect, test } from 'playwright/test';

test('recall links open the right decision and run, including a compact round trip', async ({ page, request }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	const errors: string[] = [];
	page.on('pageerror', (e) => errors.push(e.message));
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', (r) => r.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));

	const run = { id: 32, display_id: 'T00032', title: 'Review a saved example', status: 'done', type: 'general' };
	await page.route('**/api/brain/decisions/7', (r) => r.fulfill({ json: {
		id: 7, cycle_id: 'example-7', decision: {}, linked_tasks: [run],
	} }));
	await page.route('**/api/pipeline/tasks/T00032/audit', (r) => r.fulfill({ json: {
		task: run, audit_log: [], tool_calls: [], transcript: [],
	} }));
	try {
		await page.goto('/brain/decisions/7');
		const drawer = page.getByRole('dialog', { name: 'Decision detail' });
		const back = page.getByRole('button', { name: '← Back', exact: true });
		await expect(drawer).toContainText('example-7');
		await expect(page).toHaveURL(/\/brain\?tab=decisions&d_id=7$/);
		const task = drawer.getByRole('link', { name: 'T00032', exact: true });
		await expect(task).toHaveAttribute('href', '/tasks/T00032?returnTo=%2Fbrain%3Ftab%3Ddecisions%26d_id%3D7');
		await task.click();
		await expect(page).toHaveURL(/\/tasks\/T00032\?returnTo=%2Fbrain%3Ftab%3Ddecisions%26d_id%3D7$/);
		await expect(page.getByRole('heading', { name: 'T00032' })).toBeVisible();
		const raw = page.getByRole('button', { name: 'Raw JSON', exact: true });
		await expect(raw).toBeInViewport({ ratio: 1 });
		await raw.click();
		await expect(raw).toHaveAttribute('aria-pressed', 'true');
		await back.click();
		await expect(drawer).toContainText('example-7');
		await expect(page).toHaveURL(/\/brain\?tab=decisions&d_id=7$/);
		await expect(task).toBeVisible();

		await page.goto('/brain/tasks/32');
		await expect(page).toHaveURL(/\/tasks\/T00032\?returnTo=%2Fbrain$/);
		await expect(page.getByRole('heading', { name: 'T00032' })).toBeVisible();
		await page.goto('/tasks/T00032?returnTo=about%3Ablank');
		await back.click();
		await expect(page).toHaveURL(/\/agents\?tab=tasks$/);
		expect(errors).toEqual([]);
	} finally {
		await page.unrouteAll({ behavior: 'wait' });
	}
});
