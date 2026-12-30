import { expect, test } from 'playwright/test';

test('a lost idea response is safe to retry and an intentional repeat gets its own task', async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBeTruthy();
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', (route) => route.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));

	// Let the real API commit the first task, then lose only its reply.
	const receipts: Array<{ task_id: number; submission_id: string; disposition: string }> = [];
	await page.route('**/api/ideas', async (route) => {
		if (route.request().method() !== 'POST') return route.continue();
		const response = await route.fetch();
		expect(response.status()).toBe(200);
		const receipt = await response.json();
		expect(receipt.ok, JSON.stringify(receipt)).toBe(true);
		expect(receipt.submission_id).toBe(route.request().postDataJSON().submission_id);
		receipts.push(receipt);
		if (receipts.length === 1) {
			return route.fulfill({ status: 503, json: { detail: 'Interrupted response. Retry submission.' } });
		}
		return route.fulfill({ response });
	});
	await page.goto('/lab');
	await page.getByRole('button', { name: '+ Submit idea' }).click();
	const dialog = page.getByRole('dialog', { name: 'Submit an idea' });
	const draft = dialog.getByPlaceholder('What the market does', { exact: false });
	const submit = dialog.getByRole('button', { name: 'Submit idea', exact: true });
	const text = 'Compare a synthetic range with the preceding session.';
	await draft.fill(text);
	await submit.click();
	await expect(dialog.getByRole('alert')).toBeVisible();
	await dialog.getByRole('button', { name: 'Close', exact: true }).click();
	await page.getByRole('button', { name: '+ Submit idea' }).click();
	await expect(draft).toHaveValue(text);
	await dialog.getByRole('button', { name: 'Retry same submission' }).click();
	await expect(dialog.getByRole('link', { name: 'View task' })).toHaveAttribute('href', /tasks\/T\d+/);
	await expect(dialog).toContainText('Already received as task');
	expect(receipts.map((receipt) => receipt.disposition)).toEqual(['created', 'reused']);
	expect(receipts[1].task_id).toBe(receipts[0].task_id);
	expect(receipts[1].submission_id).toBe(receipts[0].submission_id);

	await dialog.getByRole('button', { name: 'Submit another' }).click();
	await draft.fill(text);
	await submit.click();
	await expect(dialog).toContainText('Queued as task');
	expect(receipts).toHaveLength(3);
	expect(receipts[2].task_id).not.toBe(receipts[0].task_id);
	expect(receipts[2].submission_id).not.toBe(receipts[0].submission_id);
	await dialog.getByRole('button', { name: 'Done' }).click();
	await expect(dialog).toHaveCount(0);
});
