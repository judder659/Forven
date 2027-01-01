import { expect, test, type Page } from 'playwright/test';
import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

async function paperData(action: 'seed' | 'correct' | 'pilot') {
	const home = process.env.FORVEN_E2E_PAPER_HOME;
	if (!home) throw new Error('Missing disposable API home');
	await promisify(execFile)('python', ['-m', 'tests.mission_paper_browser', home, action], {
		cwd: fileURLToPath(new URL('../../', import.meta.url)),
		env: Object.fromEntries(Object.entries(process.env).filter(([key]) =>
			/^(PATH|SYSTEMROOT|WINDIR|LANG|TEMP|TMP|TMPDIR)$/i.test(key))),
	});
}

const confirm = (page: Page) => page.getByRole('dialog').getByTestId('desk-confirm-go');
const draft = (page: Page) => page.getByRole('button', { name: 'Create mission draft' });
async function open(page: Page, title: string) {
	await page.getByRole('article').filter({ hasText: title }).getByRole('link', { name: 'Review proposal' }).click();
	await expect(page).toHaveURL(/proposal=[a-f0-9]{32}/);
	await expect(page.getByRole('heading', { name: 'Paper proposal', exact: true })).toBeVisible();
}

test('inspect paper gaps, dismiss, link one draft across two tabs, freeze and recheck', async ({ page, context, request }) => {
	test.setTimeout(120_000);
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await context.route('**/api/settings', route => route.fulfill({ json }));
	await context.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await paperData('seed');
	await page.setViewportSize({ width: 320, height: 720 });
	await page.goto('/agents?tab=discoveries');
	await page.getByRole('link', { name: 'Inspect paper portfolio' }).click();
	const latest = page.getByRole('button', { name: 'Check latest week' });
	for (let n = 0; n < 2; n++) {
		const response = page.waitForResponse(r => r.url().endsWith('/observations') && r.request().method() === 'POST');
		await latest.press('Enter');
		expect((await response).ok()).toBe(true);
		await expect(page.getByText('No proposals on this page.')).toBeVisible();
	}
	await page.getByRole('button', { name: 'Compare two weeks' }).press('Enter');
	await open(page, 'concentration in BTC');
	await page.getByLabel('Dismissal reason').selectOption('already_investigating');
	await page.getByRole('button', { name: 'Dismiss proposal' }).press('Enter');
	await expect(page.getByRole('dialog').getByRole('button', { name: 'Cancel' })).toBeFocused();
	await page.keyboard.press('Tab');
	await expect(confirm(page)).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(page.getByText(/Already investigating · Recheck/)).toBeVisible();
	await page.getByRole('link', { name: 'Back to paper portfolio' }).click();
	await open(page, 'shared exposure');
	const link = page.url();
	await page.getByRole('link', { name: 'First week' }).click();
	await page.getByText('Compare new paper admissions').click();
	await expect(page.getByText(/Control · S81001, S81002/)).toBeVisible();
	await expect(page.getByRole('heading', { name: 'Exclude S81001 Add S81003' })).toBeVisible();
	await page.goto(link);
	await page.getByRole('link', { name: 'Second week and simulations' }).click();
	await expect(page).toHaveURL(/observation=[a-f0-9]{64}/);
	await page.reload();
	await page.getByText('Simulate portfolio changes').click();
	await expect(page.getByText('Exclude S81001 and S81002')).toBeVisible();
	const report = page.getByRole('region', { name: 'Paper observations' });
	expect(await report.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
	await page.goto(link);
	await draft(page).press('Enter');
	const other = await context.newPage();
	await other.goto(link);
	await draft(other).press('Enter');
	const responses = [page, other].map(tab => tab.waitForResponse(r => r.url().endsWith('/commands') && r.request().method() === 'POST'));
	await Promise.all([confirm(page).press('Enter'), confirm(other).press('Enter')]);
	const [a, b] = await Promise.all(responses);
	expect(a.ok() && b.ok()).toBe(true);
	expect(await a.json()).toEqual(await b.json());
	await other.close();
	await page.getByRole('link', { name: 'Open linked mission' }).click();
	const mission = page.getByRole('region', { name: 'Mission details' });
	await expect(mission).toContainText('Draft');
	await mission.getByRole('button', { name: 'Start mission' }).press('Enter');
	await expect(page.getByRole('dialog')).toContainText('No model calls or queued work');
	await confirm(page).press('Enter');
	await expect(mission).toContainText('Check the frozen week');
	await mission.getByRole('link', { name: 'View paper proposal' }).click();
	await expect(page.getByText(/Forward check · Unresolved/)).toBeVisible();
	await page.getByRole('link', { name: 'Back to paper portfolio' }).click();
	await open(page, 'concentration in long');
	await draft(page).press('Enter');
	await paperData('correct');
	const stale = page.waitForResponse(r => r.url().endsWith('/commands') && r.request().method() === 'POST');
	await confirm(page).press('Enter');
	expect((await stale).status()).toBe(409);
	await expect(draft(page)).toHaveCount(0);
	await page.goto(link);
	await expect(page.getByText(/Evidence changed or expired/)).toBeVisible();
	await expect(page.getByText(/Forward check/)).toHaveCount(0);

	// The shadow consumer records decisions without changing either tab's work.
	const missions = async () => (await request.get('/api/research/missions')).json();
	const before = await missions();
	await page.goto('/agents?tab=missions');
	const queue = page.getByRole('region', { name: 'Shadow coordination' });
	await queue.getByRole('button', { name: 'Shadow coordination' }).press('Enter');
	const check = queue.getByRole('button', { name: 'Check next batch' });
	await expect(check).toBeEnabled();
	await expect(queue.getByText(/No scheduled checks recorded/)).toBeVisible();
	await check.press('Enter');
	await expect(queue.getByText(/The operator dismissed this proposal/)).toBeVisible();
	await expect(queue.getByText(/The proposal has a linked draft/)).toBeVisible();
	await expect(queue.getByText(/Mission snapshot/).first()).toBeVisible();
	const count = await queue.getByRole('listitem').count();
	await check.press('Enter');
	await expect(check).toBeEnabled();
	await expect(queue.getByRole('listitem')).toHaveCount(count);
	expect(await missions()).toEqual(before);
	expect(await queue.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
	await queue.getByRole('link', { name: /^Open mission/ }).first().press('Enter');
	await expect(mission).toBeVisible();
});

test('assisted research requires one current acceptance and stop releases the queued assignment', async ({ page, context, request }) => {
	test.setTimeout(90_000);
	await paperData('pilot');
	const settings = await request.get('/api/settings');
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await context.route('**/api/settings', route => route.fulfill({ json }));
	await context.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	await page.setViewportSize({ width: 320, height: 720 });
	await page.goto('/agents?tab=missions');
	const panel = page.getByRole('region', { name: 'Research coordination' });
	const press = (name: string) => page.getByRole('button', {name, exact: true}).press('Enter');
	await press('Research coordination');
	await press('Edit research policy');
	await panel.getByLabel('Research mode').selectOption('assisted');
	await panel.getByLabel('Synthetic volume comparison').check();
	await press('Review grant');
	await press('Confirm grant');
	await press('Check for work');
	await press('Confirm check');
	await expect(panel.getByRole('button', { name: 'Accept research' })).toBeVisible();
	const state = async () => (await (await request.get('/api/research/policy')).json());
	expect((await state()).week.started).toBe(0);
	await press('Accept research');
	await press('Confirm acceptance');
	await expect(panel.getByRole('link', { name: 'Open research mission' })).toBeVisible();
	const beforeStop = await state();
	expect(beforeStop.week.started).toBe(1);
	expect(await panel.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
	await press('Decision history');
	await expect(panel.getByText(/Accepted for admission checks/)).toBeVisible();
	// Hold one report response until the keyboard stop and its readback finish.
	let release!: () => void;
	const delayed = new Promise<void>(resolve => { release = resolve; });
	await page.route('**/api/research/policy', async route => {
		await delayed;
		await route.fulfill({ json: beforeStop });
	}, { times: 1 });
	try {
		const requested = page.waitForRequest(req => req.method() === 'GET' && req.url().endsWith('/api/research/policy'));
		await press('Refresh research');
		await requested;
		await expect(panel.getByRole('button', { name: 'Stop research' })).toBeEnabled();
		await press('Stop research');
		await expect(panel.getByText(/Saved Stopped research/)).toBeVisible();
	} finally {
		release();
	}
	await expect.poll(async () => (await state()).policy.effective_mode).toBe('stopped');
	const final = await state();
	await expect(panel.getByText(`Stopped research · v${final.policy.version}`, { exact: true })).toBeVisible();
	expect(final.policy.active_experiments).toBe(0);
	expect(final.items[0].state).toBe('stopped');
	await page.reload();
	await press('Research coordination');
	await expect(panel.getByRole('button', { name: 'Edit research policy' })).toBeVisible();
	expect((await state()).items).toHaveLength(1);

	// A saved Brain link only reads its own decision when the operator asks.
	const saved = final.items[0];
	const reads: string[] = [];
	const writes: string[] = [];
	page.on('request', req => {
		const path = new URL(req.url()).pathname;
		if (!/^\/api\/(brain|research|agent-tasks)(\/|$)/.test(path)) return;
		if (!['GET', 'OPTIONS', 'HEAD'].includes(req.method())) writes.push(path);
		if (req.method() === 'GET' && path.startsWith('/api/research/policy/decisions/')) reads.push(path);
	});
	await panel.getByRole('link', { name: `Brain decision #${saved.brain_id}`, exact: true }).click();
	const drawer = page.getByRole('dialog', { name: 'Decision detail' });
	const why = drawer.getByRole('button', { name: 'Why this research?' });
	await expect(why).toBeVisible();
	await expect(drawer.getByText('Research status · Stopped')).toBeVisible();
	expect(reads).toEqual([]);
	await why.press('Enter');
	await expect(drawer).toContainText(saved.plan.question);
	await expect(drawer).toContainText(`Control · ${saved.plan.control}`);
	await expect(drawer).toContainText(`Decision #${saved.brain_id} v${saved.version}`);
	await expect(drawer).toContainText(saved.evidence_digest);
	expect(reads).toEqual([`/api/research/policy/decisions/${saved.id}`]);
	await drawer.getByRole('button', { name: 'What happened?' }).press('Enter');
	await expect(drawer).toContainText(saved.reason);
	await expect(drawer).toContainText('Synthetic demo · Assisted · Stopped');
	expect(await drawer.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
	await drawer.getByRole('link', { name: 'Open mission and review actions' }).click();
	await expect(page).toHaveURL(url => url.searchParams.get('missionId') === saved.mission_id);
	await expect(page.getByRole('region', { name: 'Mission details' })).toBeVisible();
	expect(writes).toEqual([]);
	const after = await state();
	expect(after.items).toEqual(final.items);
	expect(after.week.started).toBe(1);
	expect(after.policy.active_experiments).toBe(0);
});
