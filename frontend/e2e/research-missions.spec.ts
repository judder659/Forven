import { expect, test, type Page } from 'playwright/test';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import type { MissionDraft, MissionPage, ResearchMission } from '../src/lib/api/researchMissions';
import type { ReviewRecord, ReviewResponse } from '../src/lib/api/researchReviews';

test.beforeEach(async ({ context, request }) => {
	const settings = await request.get('/api/settings');
	expect(settings.ok()).toBe(true);
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await context.route('**/api/settings', route => route.fulfill({ json }));
	await context.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
});
test.afterEach(async ({ page, context }) => {
	await page.unrouteAll({ behavior: 'wait' });
	await context.unrouteAll({ behavior: 'wait' });
});

const tab = (page: Page, name: RegExp) => page.getByRole('navigation', { name: 'Agents sections' }).getByRole('button', { name });
const details = (page: Page) => page.getByRole('region', { name: 'Mission details' });
const confirm = (page: Page) => page.getByRole('dialog').getByTestId('desk-confirm-go');

function workerStep(id: string, action: 'interrupt' | 'continue' | 'study' | 'review' | 'compare') {
	const home = process.env.FORVEN_E2E_MISSION_HOME;
	if (!home) throw new Error('Missing disposable API home');
	return promisify(execFile)('python', ['-m', 'tests.mission_browser_worker', home, id, action], {
		cwd: fileURLToPath(new URL('../../', import.meta.url)), timeout: action === 'study' ? 90_000 : 50_000,
		env: Object.fromEntries(Object.entries(process.env).filter(([key]) =>
			/^(PATH|SYSTEMROOT|WINDIR|LANG|TEMP|TMP|TMPDIR|OMP_NUM_THREADS|OPENBLAS_NUM_THREADS)$/i.test(key))),
	});
}

async function exerciseReview(page: Page, id: string) {
	const review = page.getByRole('region', { name: 'Evidence review for revision 1' });
	await expect(review).toContainText('Observation only');
	await expect(review).toContainText('Recommendation held');
	await review.getByRole('button', { name: 'Request review' }).press('Enter');
	await review.getByLabel('Reason for review decision').fill('Check all four frozen receipts.');
	await review.getByRole('button', { name: 'Check decision' }).press('Enter');
	await expect(page.getByRole('dialog')).toContainText('Review version');
	await expect(page.getByRole('dialog')).toContainText('300 seconds');
	await expect(page.getByRole('dialog')).toContainText('$0.00');
	await expect(page.getByRole('dialog').getByRole('button', { name: 'Cancel' })).toBeFocused();
	await page.keyboard.press('Tab');
	await expect(confirm(page)).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(review).toContainText('Queued · Review version');
	await workerStep(id, 'review');
	await expect(review).toContainText('First critique', { timeout: 15_000 });
	await expect(review).toContainText('Skeptic');
	await expect(review).toContainText('Recommendation held');
	await fitsNarrowScreen(page);
	return review;
}

async function fitsNarrowScreen(page: Page) {
	const workspace = page.getByTestId('research-missions');
	await expect(workspace).toBeVisible();
	expect(await workspace.evaluate(node => Math.max(
		node.scrollWidth - node.clientWidth,
		node.getBoundingClientRect().right - window.innerWidth,
	))).toBeLessThanOrEqual(1);
}

async function exerciseDiscoveries(page: Page, id: string, expectedSample: string) {
	const history = page.getByTestId('research-discoveries');
	await page.getByRole('link', { name: 'View in Discoveries' }).press('Enter');
	await expect(page).toHaveURL('/agents?tab=discoveries&missionId=' + id);
	await expect(history).toContainText('0 trusted findings');
	await expect(history).toContainText('No saved results yet');
	const check = history.getByRole('button', { name: 'Check for new results' });
	await check.press('Enter');
	await expect(history).toContainText('1 new or updated on this page');
	await expect(history).toContainText('Agents cannot use them as guidance');
	await expect(history).toContainText(expectedSample);
	await history.getByRole('button', { name: 'Save this page' }).press('Enter');
	await expect(history).toContainText('Saved 1 result to history.');
	await check.press('Enter');
	await expect(history).toContainText('1 unchanged');
	await expect(history.getByRole('button', { name: 'Save this page' })).toHaveCount(0);
	await history.getByRole('button', { name: 'Close preview' }).press('Enter');
	await history.getByLabel('Search history').fill('no matching comparison');
	await history.getByRole('button', { name: 'Search', exact: true }).press('Enter');
	await expect(history).toContainText('No matching results');
	await history.getByRole('button', { name: 'Clear filters' }).press('Enter');
	await history.getByRole('link', { name: 'View details' }).press('Enter');
	await expect(history).toContainText('Why this stays in history');
	const finding = new URL(page.url()).searchParams.get('finding');
	expect(finding).toMatch(/^[a-f0-9]{64}$/);
	await page.reload();
	await expect(history).toContainText(expectedSample);
	await history.getByText('Evidence and versions').press('Enter');
	await expect(history).toContainText(finding!);
	await expect(history).toContainText(id);
	expect(await history.evaluate(node => Math.max(
		node.scrollWidth - node.clientWidth, node.getBoundingClientRect().right - window.innerWidth,
	))).toBeLessThanOrEqual(1);
	await history.getByRole('link', { name: 'Open mission' }).press('Enter');
	await expect(page).toHaveURL('/agents?tab=missions&missionId=' + id);
	await expect(details(page)).toContainText('Completed');
}

test('Discoveries works without provider setup and still shows critical service notices', async ({ page }) => {
	await page.route('**/api/agents/provider-health', route => route.fulfill({ json: {
		count: 1, warnings: [{ agent_id: 'example-worker', provider: 'offline-example', fallback: null }],
		runtime: [{ provider: 'existing-provider', state: 'down', kind: 'quota', message: 'Test provider quota exhausted' }],
	} }));
	await page.goto('/agents?tab=discoveries');
	const history = page.getByTestId('research-discoveries');
	const setup = page.getByRole('button', { name: 'Connect provider', exact: true });
	const critical = page.getByRole('alert').filter({ hasText: 'Test provider quota exhausted' });
	await expect(history).toContainText('0 trusted findings');
	await expect(critical).toBeVisible();
	await expect(setup).toHaveCount(0);
	await tab(page, /^Overview/).press('Enter');
	await expect(setup).toBeVisible();
	await tab(page, /^Discoveries/).press('Enter');
	await expect(history.getByRole('button', { name: 'Check for new results' })).toBeEnabled();
	await expect(setup).toHaveCount(0);
	await expect(critical).toBeVisible();
});

test('draft survives a lost receipt and an older tab cannot start a changed comparison', async ({ page, context, request }) => {
	test.setTimeout(60_000);
	// Let the disposable API commit both requests. Lose only the first response.
	const submissions: MissionDraft[] = [];
	const receipts: ResearchMission[] = [];
	await page.route('**/api/research/missions', async route => {
		if (route.request().method() !== 'POST') return route.continue();
		submissions.push(route.request().postDataJSON());
		const response = await route.fetch();
		expect(response.ok()).toBe(true);
		receipts.push(await response.json());
		if (receipts.length === 1) return route.abort('connectionreset');
		await route.fulfill({ response });
	});
	await page.setViewportSize({ width: 320, height: 740 });
	await page.goto('/agents');
	await tab(page, /^Missions$/).press('Enter');
	await expect(page).toHaveURL(/\/agents\?tab=missions$/);
	const demo = page.getByRole('radio', { name: 'Synthetic demo' });
	await expect(demo).not.toBeChecked();
	await page.getByRole('button', { name: 'Fill demo example' }).press('Enter');
	await expect(demo).toBeChecked();
	await expect(page.getByLabel('Research question')).toBeFocused();
	await page.getByLabel('Model cost (USD)').fill('0');
	await fitsNarrowScreen(page);

	await tab(page, /^Runs/).click();
	await expect(page.getByRole('dialog', { name: 'Discard unsaved changes?' })).toBeVisible();
	await page.keyboard.press('Escape');
	await expect(demo).toBeChecked();
	await page.getByRole('button', { name: 'Save draft' }).press('Enter');
	await expect(page.getByText(/Receipt missing/)).toBeVisible();
	await page.getByRole('button', { name: 'Refresh missions' }).click();
	await expect(page.getByRole('button', { name: 'Save draft' })).toBeDisabled();
	expect(submissions).toHaveLength(1);
	await page.getByRole('button', { name: 'Retry same request' }).press('Enter');
	await expect(details(page)).toContainText('Draft');
	expect(submissions).toEqual([submissions[0], submissions[0]]);
	expect(receipts.map(r => r.id)).toEqual([receipts[0].id, receipts[0].id]);
	const { id, version } = receipts[0];
	const path = '/agents?tab=missions&missionId=' + id;
	await expect(page).toHaveURL(path);
	await fitsNarrowScreen(page);

	// This tab missed the other operator's events. Its POST must reach the
	// real expected-version check even on a slow machine with active polling.
	await page.route('**/api/research/missions/*/events?*', route => route.fulfill({
		json: { version, items: [], has_more: false, next_cursor: null },
	}));
	const other = await context.newPage();
	const edited = 'Use the same synthetic control for a later-period comparison.';
	try {
		await other.goto(path);
		await details(other).getByRole('button', { name: 'Edit draft' }).click();
		await other.getByLabel('Research question').fill(edited);
		await other.getByRole('button', { name: 'Review changes' }).click();
		await confirm(other).click();
		await expect(details(other)).toContainText(edited);
	} finally {
		await other.close();
	}

	const start = details(page).getByRole('button', { name: 'Start mission' });
	await start.press('Enter');
	await expect(page.getByRole('dialog').getByRole('button', { name: 'Cancel' })).toBeFocused();
	await page.keyboard.press('Tab');
	await expect(confirm(page)).toBeFocused();
	const stale = page.waitForResponse(r => r.url().endsWith('/commands') && r.request().method() === 'POST');
	await page.keyboard.press('Enter');
	expect((await stale).status()).toBe(409);
	await expect(page.getByText(/Review the latest version/)).toBeVisible();
	await expect(details(page)).toContainText(edited);
	await expect(details(page)).toContainText('Draft');
	await page.unroute('**/api/research/missions/*/events?*');

	await start.click();
	await expect(page.getByRole('dialog')).toContainText(edited);
	await confirm(page).click();
	await expect(details(page)).toContainText('Active');
	// The control-plane fixture has no worker. Neither pause nor resume may
	// create another task or claim that the paired comparison has finished.
	const queued = await (await request.get('/api/research/missions/' + id)).json() as ResearchMission;
	expect(queued.attempts).toHaveLength(1);
	expect(queued.attempts[0].status).toBe('queued');
	await details(page).getByRole('button', { name: 'Pause', exact: true }).press('Enter');
	await confirm(page).press('Enter');
	await expect(details(page)).toContainText('Paused');
	await page.reload();
	await details(page).getByRole('button', { name: 'Resume', exact: true }).press('Enter');
	await confirm(page).press('Enter');
	await expect(details(page)).toContainText('Active');
	const resumed = await (await request.get('/api/research/missions/' + id)).json() as ResearchMission;
	expect(resumed.attempts).toEqual(queued.attempts);
	expect(resumed.usage.experiments).toBe(0);
	await fitsNarrowScreen(page);
	await details(page).getByRole('button', { name: 'Cancel mission' }).click();
	await page.getByLabel('Reason for this decision').fill('End the isolated comparison.');
	await page.getByRole('button', { name: 'Review changes' }).click();
	await confirm(page).click();
	await expect(details(page)).toContainText('Cancelled');
	await page.reload();
	await expect(details(page)).toContainText('End the isolated comparison.');
	await expect(start).toHaveCount(0);
	const events = await request.get('/api/research/missions/' + id + '/events');
	expect(events.ok()).toBe(true);
	const actions = (await events.json()).items.map((event: { action: string }) => event.action);
	expect(actions.filter((action: string) => action === 'create')).toHaveLength(1);
	expect(actions.filter((action: string) => action === 'start')).toHaveLength(1);
	expect(actions.slice(-3)).toEqual(['pause', 'resume', 'cancel']);
	await tab(page, /^Runs/).click();
	await expect(page).toHaveURL('/agents?tab=tasks');
});

test('a direct report survives provider loss and keeps task links separate from ordinary runs', async ({ page }) => {
	const id = '47'.repeat(16);
	const path = '/agents?tab=missions&missionId=' + id;
	const time = '2026-01-01T10:00:00Z';
	const scope = { market: 'BTC/USDT', timeframe: '4h', rule_digest: 'd'.repeat(64) };
	const claim = 'Adding a volume filter improves net return on sideways pullbacks.';
	const control = 'Identical rule without the volume filter.';
	const run = { id: 32, display_id: 'T00032', title: 'Compare pullbacks', status: 'done', type: 'general' };
	const mission: ResearchMission = {
		...scope, id, source: 'synthetic', objective: 'Did the volume filter help?', state: 'completed', version: 5,
		reason: null, stop_reason: 'Comparison finished.', summary: 'Synthetic demo. The filter did not improve net return.',
		next_action: 'Inspect the retained evidence.', created_at: time, updated_at: time,
		limits: { max_experiments: 2, max_tokens: 100_000, max_cost_microusd: 10_000_000, deadline: time },
		usage: { experiments: 1, tokens: 16, pending_tokens: 0, cost_microusd: 0, pending_microusd: 0 },
		pending_stops: 0, allowed_actions: [], reservations: [], strategy_id: null, handoff: null, deadline_elapsed: false,
		experiments: [{
			id: 'e1', mission_id: id, hypothesis_id: 'h1', revision: 1, state: 'completed', claim, control,
			minimum_trades: 30, cutoff: time, plan_digest: 'a'.repeat(64), conclusion: 'contradicted', reason: null,
			report: { proposed: { trades: 42, net_pct: 0.8 }, control: { trades: 45, net_pct: 1.1 },
				difference_pp: -0.3, preview_trials: 2, selection_end: time, summary: 'No lift.' },
			evidence: [{ kind: 'comparison', reference: 'sample-1', visibility: 'operator', as_of: time, missing_reason: null }],
		}],
		attempts: [{ id: 'a1', experiment_id: 'e1', task_id: 32, task_display_id: run.display_id,
			step: 'compare', attempt_number: 1, status: 'completed', failure_class: null, started_at: time, ended_at: time }],
	};
	const history: MissionPage = {
		enabled: false, disabled_reason: 'Only saved results are available.', items: [mission], next_cursor: null,
		capability: { ...scope, claim, control, description: 'Matched comparisons', minimum_trades: 30,
			provider: 'local_fixture', fixture_tokens: 16, sources: ['synthetic', 'local'] },
	};
	const writes: string[] = [];
	await page.route('**/api/research/**', route => {
		const req = route.request();
		if (req.method() !== 'GET') writes.push(req.method());
		const url = new URL(req.url());
		const json = url.pathname.endsWith('/missions') ? history :
			url.pathname.endsWith('/events') ? { version: 5, items: [], next_cursor: null, has_more: false } : mission;
		return route.fulfill({ json });
	});
	await page.route('**/api/agents/provider-health', route => route.fulfill({ status: 503, json: { detail: 'offline' } }));
	await page.route('**/api/pipeline/tasks/*/audit', route => {
		const ordinary = route.request().url().includes('/T00033/');
		const task = ordinary ? { ...run, id: 33, display_id: 'T00033', title: 'An independent task' } : run;
		return route.fulfill({ json: { task, audit_log: [], tool_calls: [], transcript: [] } });
	});
	await page.setViewportSize({ width: 320, height: 740 });
	await page.goto(path);
	const result = page.getByRole('region', { name: 'Experiment revision 1' });
	await expect(result).toContainText('Contradicted');
	await expect(result).toContainText('42 trade records');
	await expect(result).toContainText('45 trade records');
	await expect(result).toContainText('Separate counts are unavailable.');
	await expect(result).toContainText('-0.3 pp');
	await expect(result).toContainText(control);
	await expect(page.getByRole('region', { name: 'Limits and usage' })).toContainText('$0.00');
	await expect(page.getByRole('button', { name: 'Start mission' })).toHaveCount(0);
	await result.getByText(/Plan and evidence/).press('Enter');
	await expect(result.getByText('sample-1')).toBeVisible();
	await fitsNarrowScreen(page);
	await page.getByRole('link', { name: /Open run T00032/ }).click();
	await expect(page.getByRole('heading', { name: 'T00032' })).toBeVisible();
	await page.getByRole('button', { name: '← Back', exact: true }).click();
	await expect(page).toHaveURL(path);
	await expect(result).toContainText(claim);
	await page.goto('/tasks/T00033');
	await expect(page.getByRole('heading', { name: 'T00033' })).toBeVisible();
	await page.getByRole('button', { name: '← Back', exact: true }).click();
	await expect(page).toHaveURL('/agents?tab=tasks');
	expect(writes).toEqual([]);
});

test('keyboard reconciliation settles the saved response and resumes the real offline worker', async ({ page, request }) => {
	test.setTimeout(120_000);
	const collection = '/api/research/missions';
	const { capability } = await (await request.get(collection)).json() as MissionPage;
	const draft: MissionDraft = {
		submission_id: randomUUID(), source: 'synthetic', objective: capability.claim,
		market: capability.market, timeframe: capability.timeframe, rule_digest: capability.rule_digest,
		limits: { max_cost_microusd: 0, max_tokens: 16, max_experiments: 1, deadline: new Date(Date.now() + 3_600_000).toISOString() },
	};
	const created = await request.post(collection, { data: draft });
	expect(created.ok()).toBe(true);
	const { id, version } = await created.json() as ResearchMission;
	const record = collection + '/' + id;
	const start = await request.post(record + '/commands', { data: {
		command_id: randomUUID(), action: 'start', expected_version: version,
	} });
	expect((await start.json()).state).toBe('active');
	const read = async () => await (await request.get(record)).json() as ResearchMission;
	await workerStep(id, 'interrupt');
	const held = await read();
	expect(held.state).toBe('blocked');
	expect(held.usage).toMatchObject({ tokens: 0, pending_tokens: 16, experiments: 0 });
	expect(held.reservations).toHaveLength(1);
	await page.setViewportSize({ width: 320, height: 740 });
	await page.goto('/agents?tab=missions&missionId=' + id);
	const resume = details(page).getByRole('button', { name: 'Resume', exact: true });
	const reconcile = page.getByRole('button', { name: 'Reconcile usage' });
	await expect(reconcile).toBeVisible();
	await expect(resume).toHaveCount(0);
	await reconcile.press('Enter');
	await page.getByLabel('Reason for this decision').fill('Apply the saved offline response once.');
	await page.getByRole('button', { name: 'Review changes' }).press('Enter');
	await expect(page.getByRole('dialog')).toContainText(held.reservations[0].id);
	await confirm(page).press('Enter');
	await expect(resume).toBeVisible();
	await expect(reconcile).toHaveCount(0);
	const settled = await read();
	expect(settled.state).toBe('blocked');
	expect(settled.usage).toMatchObject({ tokens: 16, pending_tokens: 0, experiments: 0 });
	await page.reload();
	await resume.press('Enter');
	await confirm(page).press('Enter');
	await expect(details(page)).toContainText('Active');
	await workerStep(id, 'continue');
	const result = page.getByRole('region', { name: 'Experiment revision 1' });
	await expect(result).toContainText('Contradicted', { timeout: 15_000 });
	await expect(result).toContainText('4 simulations');
	await expect(result).toContainText('32 closes · 1 marked open');
	await expect(result).toContainText('80 closes · 1 marked open');
	await expect(result).toContainText('Only closed trades count toward the minimum sample.');
	await result.getByText(/Plan and evidence/).press('Enter');
	await result.getByRole('button', { name: 'Read frozen plan' }).press('Enter');
	await expect(result).toContainText('3,000 bars after 210 warmup bars');
	await expect(result).toContainText('Funding included');
	await expect(result).toContainText('Disproof rule');
	await fitsNarrowScreen(page);
	const completed = await read();
	expect(completed.state).toBe('completed');
	expect(completed.reservations.map(r => r.id)).toEqual([held.reservations[0].id]);
	expect(completed.usage).toEqual({ tokens: 16, pending_tokens: 0, experiments: 1, cost_microusd: 0, pending_microusd: 0 });
	expect(completed.attempts.map(a => a.status)).toEqual(['blocked', 'completed']);
	const review = await exerciseReview(page, id);
	await expect(review).toContainText('No objections were recorded.');
	await expect(result).toContainText('Contradicted');
	await exerciseDiscoveries(page, id, '32 closed trades');

	// A different experiment on the exact same data adds no fresh input.
	const repeat = await (await request.post(collection, {
		data: { ...draft, submission_id: randomUUID() },
	})).json() as ResearchMission;
	const started = await request.post(collection + '/' + repeat.id + '/commands', { data: {
		command_id: randomUUID(), action: 'start', expected_version: repeat.version,
	} });
	expect((await started.json()).state).toBe('active');
	await workerStep(repeat.id, 'compare');
	await page.goto('/agents?tab=discoveries&missionId=' + repeat.id);
	const history = page.getByTestId('research-discoveries');
	await history.getByRole('button', { name: 'Check for new results' }).press('Enter');
	await history.getByRole('button', { name: 'Save this page' }).press('Enter');
	const through = new Date(Date.now() + 86_400_000).toISOString().slice(0, 10);
	await history.getByLabel('Saved through (UTC)').fill(through);
	await history.getByRole('button', { name: 'Search', exact: true }).press('Enter');
	await expect(page).toHaveURL(new RegExp('savedThrough=' + through));
	await history.getByRole('link', { name: 'View details' }).press('Enter');
	await expect(history.getByRole('button', { name: 'Compare studies' })).toBeVisible();
	await page.goBack();
	await expect(history.getByLabel('Saved through (UTC)')).toHaveValue(through);
	await page.reload();
	await expect(history.getByLabel('Saved through (UTC)')).toHaveValue(through);
	await history.getByRole('button', { name: 'Clear filters' }).press('Enter');
	await expect(page).toHaveURL('/agents?tab=discoveries&missionId=' + repeat.id);
	await history.getByRole('link', { name: 'View details' }).press('Enter');
	await history.getByRole('button', { name: 'Compare studies' }).press('Enter');
	const comparison = history.getByRole('region', { name: 'Study comparison' });
	await expect(comparison).toContainText('2 studies in scope');
	await expect(comparison).toContainText('1 distinct input set');
	await expect(comparison).toContainText('Same conclusion · Shared inputs');
	await expect(comparison.getByTestId('comparison-record')).toHaveCount(2);
	expect(await history.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
	await comparison.getByRole('link', { name: 'View related result' }).press('Enter');
	await expect(history).toContainText('Reviewed');
	await history.getByLabel('Correction reason').selectOption('measurement');
	await history.getByRole('button', { name: 'Flag for correction' }).press('Enter');
	await expect(history).toContainText('Flagged for correction · Measurement');
	await page.reload();
	await expect(history).toContainText('Flagged for correction · Measurement');
	await expect(history.getByRole('button', { name: 'Flag for correction' })).toHaveCount(0);
	await history.getByRole('button', { name: 'Compare studies' }).press('Enter');
	await expect(comparison).toContainText('correction request');
	await comparison.getByText('Review coverage by outcome').press('Enter');
	await expect(comparison.getByText('1 of 2 reviewed · 1 flagged')).toBeVisible();
	await history.getByRole('button', { name: 'Close comparison' }).press('Enter');
	await history.getByRole('link', { name: 'Open mission' }).press('Enter');
	await expect(page).toHaveURL('/agents?tab=missions&missionId=' + id);
	expect((await read()).usage).toEqual(completed.usage);
});

test('keyboard settings replay preserves the operator profile and records one cited response after a lost receipt', async ({ page, request }) => {
	test.setTimeout(180_000);
	const readSetting = async () => (await (await request.get('/api/settings')).json()).research_settings?.strategy_creation_max_in_flight;
	const before = await readSetting();
	expect(before).toEqual(expect.any(Number));
	await page.setViewportSize({ width: 320, height: 740 });
	await page.goto('/agents?tab=missions');
	const subject = page.getByRole('radio', { name: 'Settings replay' });
	await subject.press('Space');
	await expect(subject).toBeChecked();
	await expect(page.getByText(/Ideas in progress at once · 2/)).toBeVisible();
	await expect(page.getByText(/All four simulated queues were used during development/)).toBeVisible();
	await expect(page.getByRole('radio', { name: 'Local data' })).toHaveCount(0);
	await expect(page.getByLabel('Model cost (USD)')).toHaveValue('0');
	await fitsNarrowScreen(page);
	const created = page.waitForResponse(response =>
		response.url().endsWith('/api/research/missions') && response.request().method() === 'POST');
	await page.getByRole('button', { name: 'Save draft' }).press('Enter');
	const draft = await (await created).json() as ResearchMission;
	expect(draft).toMatchObject({
		subject: 'setting', study: { baseline: 2, variant: 4 }, source: 'synthetic', market: null, timeframe: null,
	});
	await details(page).getByRole('button', { name: 'Start mission' }).press('Enter');
	await expect(page.getByRole('dialog')).toContainText('No changes to your profile');
	await confirm(page).press('Enter');
	await expect(details(page)).toContainText('Active');
	await workerStep(draft.id, 'study');
	await page.getByRole('button', { name: 'Refresh missions' }).press('Enter');
	const result = page.getByRole('region', { name: 'Experiment revision 1' });
	await expect(result).toContainText('Contradicted', { timeout: 15_000 });
	await expect(result).toContainText('Independent confirmation requires new workloads');
	await expect(details(page)).toContainText('See Evidence review for available actions');
	await expect(result).toContainText('One Strategy Developer ran one idea at a time on a host with 4 slots');
	await expect(result).toContainText('11 jobs started earlier, 37 at the same time and 0 later');
	await expect(result).toContainText('Queue wait starts at admission');
	await expect(details(page)).toContainText('missed the required 10% gain on 4 of 4 queues');
	await expect(result.getByText('Alternative explanation')).toBeVisible();
	await expect(result.getByText(/At least 10% more in every pair/)).toBeVisible();
	for (const name of ['Primary workload', 'Confirmation workload']) {
		const workload = result.getByRole('region', { name });
		await expect(workload).toContainText('Control · Admission limit 2');
		await expect(workload).toContainText('Trial · Admission limit 4');
		await expect(workload).toContainText('1 running · 1 waiting');
		await expect(workload).toContainText('1 running · 3 waiting');
		await expect(workload).toContainText('distinct valid results');
		await workload.getByText('Cost, scan delay and wasted work').press('Enter');
		await expect(workload).toContainText('Change per repeat');
		await expect(workload).toContainText('Cost per valid result');
		await expect(workload).toContainText('Tasks claimed');
		await expect(workload).toContainText('Longest queue wait');
	}
	await result.getByText(/Plan and evidence/).press('Enter');
	await result.getByRole('button', { name: 'Read frozen plan' }).press('Enter');
	await expect(result).toContainText('Alternative explanation');
	await expect(result).toContainText('4 of 4 planned receipts');
	await expect(result).toContainText('10% more distinct valid results per hour');
	await expect(result).toContainText('The worker takes the oldest waiting idea');
	await fitsNarrowScreen(page);
	await result.getByText(/Plan and evidence/).press('Enter');

	const review = await exerciseReview(page, draft.id);
	const objection = review.getByRole('article', { name: 'Objection 1' });
	await expect(objection).toContainText('Would the result carry over to a different queue?');
	await objection.getByRole('button', { name: /Evidence/ }).first().press('Enter');
	await expect(result.locator('li[id^="evidence-"]:focus')).toHaveCount(1);
	const submitted: ReviewResponse[] = [];
	const receipts: ReviewRecord[] = [];
	await page.route('**/api/research/reviews/*/responses', async route => {
		if (route.request().method() !== 'POST') return route.continue();
		submitted.push(route.request().postDataJSON());
		const response = await route.fetch();
		expect(response.ok()).toBe(true);
		receipts.push(await response.json());
		if (receipts.length === 1) return route.abort('connectionreset');
		await route.fulfill({ response });
	});
	await objection.getByRole('button', { name: 'Respond to objection 1' }).press('Enter');
	await review.getByLabel('Response type').selectOption('ask_author');
	await expect(review.getByText(/original Simulation Agent/)).toBeVisible();
	await expect(review.getByRole('checkbox')).toHaveCount(0);
	await expect(review.getByLabel('Reason for author request')).toBeVisible();
	await review.getByLabel('Response type').selectOption('respond');
	const reply = 'The replay cannot predict a different workload. Leave the current profile unchanged.';
	await review.getByLabel('Reason for response').fill(reply);
	const check = review.getByRole('button', { name: 'Check decision' });
	await expect(check).toBeDisabled();
	await review.getByRole('checkbox', { name: /Cited by reviewer/ }).first().press('Space');
	await expect(check).toBeEnabled();
	await fitsNarrowScreen(page);
	await check.press('Enter');
	await expect(page.getByRole('dialog')).toContainText('No rerun, approval or setting change follows');
	await page.keyboard.press('Escape');
	await expect(check).toBeFocused();
	await check.press('Enter');
	await confirm(page).press('Enter');
	await expect(review.getByText(/Review receipt missing/)).toBeVisible();
	await review.getByRole('button', { name: 'Refresh review' }).press('Enter');
	await expect(review.getByText(reply, { exact: true })).toBeVisible();
	expect(submitted).toHaveLength(1);
	await review.getByRole('button', { name: 'Retry same review decision' }).press('Enter');
	await expect(review.getByText(/Decision recorded at review version/)).toBeVisible();
	expect(submitted).toEqual([submitted[0], submitted[0]]);
	expect(submitted[0]).toMatchObject({ action: 'respond', reason: reply, evidence_ids: [expect.any(String)] });
	expect(receipts[1].review?.objections[0].responses).toHaveLength(1);
	await page.reload();
	await expect(review.getByText(reply, { exact: true })).toBeVisible();
	await expect(review).toContainText('Recommendation held');
	await expect(review).toContainText('First critique');
	await expect(details(page)).toContainText('Completed');
	await review.getByText('Review history', { exact: true }).press('Enter');
	const reviewEvents = review.getByRole('list', { name: 'Review events, newest first' });
	await expect(reviewEvents).toContainText(reply);
	await expect(reviewEvents).toContainText('Review requested');
	await fitsNarrowScreen(page);
	await review.getByText('Review history', { exact: true }).press('Enter');
	// Commit a different operator decision immediately before this tab's
	// request reaches the same endpoint. The stale click must lose, even if
	// the user was still reading a previously valid confirmation.
	await page.unroute('**/api/research/reviews/*/responses');
	const escalation = 'Escalate until a separate workload is available.';
	await page.route('**/api/research/reviews/*/responses', async route => {
		const other = await request.post(route.request().url(), { data: {
			...route.request().postDataJSON(), command_id: randomUUID(), action: 'escalated', reason: escalation,
		} });
		expect(other.ok()).toBe(true);
		await route.continue();
	}, { times: 1 });
	await objection.getByRole('button', { name: 'Respond to objection 1' }).press('Enter');
	await review.getByLabel('Response type').selectOption('accepted_risk');
	await review.getByLabel('Reason for response').fill('Limit the claim to the simulated workload.');
	await review.getByRole('checkbox', { name: /Cited by reviewer/ }).first().press('Space');
	await check.press('Enter');
	const stale = page.waitForResponse(response => response.url().endsWith('/responses') && response.request().method() === 'POST');
	await confirm(page).press('Enter');
	expect((await stale).status()).toBe(409);
	await expect(review.getByText(/This review changed/).locator('..')).toBeFocused();
	await expect(objection.getByText(escalation, { exact: true })).toBeVisible();
	await expect(objection.getByText(reply, { exact: true })).toBeVisible();
	await expect(objection.getByText('Residual risk accepted', { exact: false })).toHaveCount(0);
	await expect(objection.getByRole('button', { name: 'Respond to objection 1' })).toHaveCount(0);
	await expect(review).toContainText('Recommendation held');
	expect(await readSetting()).toEqual(before);
	await fitsNarrowScreen(page);
	await exerciseDiscoveries(page, draft.id, '11 valid investigations');
	expect(await readSetting()).toEqual(before);
});

test('agent network opens the roster, reviewer and mission editor without starting work', async ({ page }) => {
	const writes: string[] = [];
	page.on('request', request => {
		const path = new URL(request.url()).pathname;
		if (request.method() !== 'GET' && /^\/api\/(agents|research)\//.test(path)) writes.push(path);
	});
	await page.emulateMedia({ reducedMotion: 'reduce' });
	await page.goto('/agents');
	const map = page.getByTestId('agent-network');
	await expect(map.getByRole('button', { name: 'Map', exact: true })).toHaveAttribute('aria-pressed', 'true');
	await expect(map.getByRole('button', { name: /^Brain/ })).toBeEnabled();
	await expect(page.getByTestId('research-output')).toBeVisible();
	for (const width of [1440, 960, 390, 320]) {
		await page.setViewportSize({ width, height: 950 });
		await expect(map).toBeVisible();
		expect(await map.evaluate(node => node.getBoundingClientRect().right - innerWidth)).toBeLessThanOrEqual(1);
		await expect.poll(() => map.locator('canvas').evaluate((el: HTMLCanvasElement) =>
			el.getContext('2d')?.getImageData(el.width / 2, el.height / 2, 1, 1).data[3]
		)).toBeGreaterThan(0);
	}
	await map.getByRole('button', { name: /^Skeptic/ }).click();
	await expect(page.getByRole('dialog', { name: 'Skeptic' })).toContainText('independent reviewer');
	await page.keyboard.press('Escape');
	await map.getByRole('button', { name: 'List', exact: true }).click();
	await expect(page.getByTestId('agents-roster')).toBeVisible();
	await map.getByRole('button', { name: 'Map', exact: true }).click();
	await map.getByRole('button', { name: /^Brain/ }).click();
	await expect(page.getByTestId('agent-drawer')).toContainText('Brain');
	await page.keyboard.press('Escape');
	await expect(page.getByTestId('agent-drawer')).toHaveCount(0);
	await page.getByTestId('agents-brief').click();
	await expect(page.getByRole('dialog')).toContainText('30-day spend');
	await page.keyboard.press('Escape');
	await page.getByRole('link', { name: 'New mission' }).click();
	await expect(page.locator('#mission-form-title')).toBeFocused();
	expect(writes).toEqual([]);
});

test('existing investigation stays visible when new paper missions are off', async ({ page }) => {
	const actions: string[] = [];
	await page.route('**/api/research/missions?*', route => route.fulfill({ json: {
		enabled: false, disabled_reason: 'Paper missions disabled', items: [], next_cursor: null,
	} }));
	await page.route('**/api/research/mainnet', route => {
		if (route.request().method() !== 'GET') {
			actions.push(route.request().method());
			return route.abort();
		}
		return route.fulfill({ json: {
			enabled: true, active: true, investigating: true, pending: false, version: 3, hold: null,
			last_check: null, next_check: null, expires_at: null, start_context: null, previous: null,
			report: {
				start: '2026-01-01', end: '2026-01-08', live_verified: 12, live_unverified: 6, paper_members: 3,
				findings: [{ key: 'live:receipts', title: 'Missing receipts', evidence: 'Six closes need verification.',
					action: 'Compare the unmatched closes with the local ledger.', repeated: false }],
				study: {
					key: 'live:receipts', title: 'Trade receipt coverage', state: 'waiting',
					control: 'Use the prior seven days.', test: 'Check the following week.',
					evidence: '12 of 18 verified', conclusion: 'Collecting a new week.',
					started_at: new Date().toISOString(), due_at: new Date(Date.now() + 5 * 86400000).toISOString(),
					evidence_digest: 'a'.repeat(64), options: [],
				},
			},
			automation: {
				enabled: true, state: 'reviewing', detail: 'One blinded review reserved.',
				task_id: null, model: 'Example model', tokens: null, estimated_microusd: null,
				expires_at: null, next_check: null,
			},
		} });
	});
	await page.goto('/agents');
	const network = page.getByTestId('agent-network');
	await expect(network.getByRole('button', { name: /^Skeptic · Working/ })).toBeVisible();
	await expect(page.getByRole('link', { name: 'New mission' })).toHaveCount(0);
	const missions = page.getByRole('region', { name: 'Active missions' });
	await missions.getByRole('button', { name: /Trade receipt coverage/ }).click();
	const dialog = page.getByRole('dialog', { name: 'Trade receipt coverage' });
	await expect(dialog).toContainText('12 of 18 verified');
	await dialog.getByRole('button', { name: 'View mainnet research' }).click();
	await expect(page.getByRole('region', { name: 'Mainnet research' })).toBeFocused();
	await page.route('**/api/brain/decisions?*', route => route.fulfill({ json: { items: [{ id: 23 }] } }));
	await page.route('**/api/brain/decisions/23', route => route.fulfill({ json: {
		id: 23, situation_summary: 'Review the latest backtests.', created_at: new Date().toISOString(),
		linked_tasks: [{ id: 17, agent_id: 'simulation-agent', status: 'running', title: 'Check the comparison' }],
	} }));
	await page.getByRole('region', { name: 'Active missions' }).getByRole('button', { name: 'View all' }).click();
	await expect(page).toHaveURL('/agents?tab=missions');
	const board = page.getByTestId('mission-control');
	await expect(board.getByTestId('investigation-board')).toContainText('Trade receipt coverage');
	await expect(board.getByTestId('investigation-board')).toContainText('One blinded review reserved.');
	await expect(board.getByTestId('brain-assignments')).toContainText('Check the comparison');
	await expect(board.getByRole('heading', { name: 'Mission control' })).toBeInViewport({ ratio: 1 });
	await expect(page.getByText('New work is unavailable')).toHaveCount(0);
	await expect(page.getByLabel('Filter missions by state')).toHaveCount(0);
	await expect(page.getByLabel('Research question')).toHaveCount(0);
	const findings = board.getByRole('region', { name: 'Findings and recommendations' });
	await findings.getByText('Missing receipts').click();
	await expect(findings.getByText('Six closes need verification.')).toBeVisible();
	for (const width of [1440, 980, 390, 320]) {
		await page.setViewportSize({ width, height: 930 });
		await fitsNarrowScreen(page);
	}
	const controls = board.getByRole('button', { name: 'Research controls' });
	await controls.click();
	await expect(board.getByRole('button', { name: 'Stop checks' })).toBeVisible();
	await controls.click();
	await page.getByRole('button', { name: 'Refresh missions' }).click();
	await expect(board.getByTestId('investigation-board')).toBeVisible();
	await page.reload();
	await expect(board.getByTestId('investigation-board')).toContainText('Trade receipt coverage');
	expect(actions).toEqual([]);
});

test('agent profile tabs and model routing work on mobile and desktop without saving', async ({ page }) => {
	const writes: string[] = [];
	page.on('request', request => {
		const path = new URL(request.url()).pathname;
		if (request.method() !== 'GET' && /^\/api\/(forven\/(agents|model-policy)|settings|brain\/auxiliary)/.test(path)) writes.push(path);
	});
	const ids = ['brain', 'quant-researcher', 'simulation-agent', 'strategy-developer', 'risk-manager', 'full-stack-engineer'];
	const names = ['Brain', 'Quant Researcher', 'Simulation Agent', 'Strat Dev', 'Risk Manager', 'Full-Stack Engineer'];
	const backup = { provider: 'lmstudio', model_id: 'local-model' };
	await page.route('**/api/forven/auth/providers', route => route.fulfill({ json: { providers: [
		{ provider: 'openai', connected: true, configured: true, status: 'active' },
		{ provider: 'lmstudio', connected: false, configured: false, status: 'not_configured' },
	] } }));
	await page.route('**/api/forven/agents', route => route.fulfill({ json: ids.map((id, i) => ({
		id, name: names[i], model: 'openai', model_id: 'example-model',
	})) }));
	await page.route('**/api/forven/agents/model-options*', route => route.fulfill({ json: { options: [
		{ key: 'openai:example-model', model_id: 'example-model', provider: 'openai', enabled: true, label: 'OpenAI Example' },
	] } }));
	await page.route('**/api/forven/model-policy', route => route.fulfill({ json: {
		fallback_chains: Object.fromEntries(ids.map(id => ['agent:' + id, [backup]])),
	} }));
	await page.goto('/agents?agent=brain');
	const profile = page.getByTestId('agent-drawer');
	const sections = profile.getByRole('navigation', { name: 'Agent sections' });
	for (const width of [320, 1440]) {
		await page.setViewportSize({ width, height: 920 });
		for (const name of ['Overview', 'Runs', 'Memory', 'Instructions', 'Tools', 'Settings']) {
			const tab = sections.getByRole('button', { name, exact: true });
			await tab.click();
			await expect(tab).toHaveAttribute('aria-current', 'page');
			expect(await profile.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
		}
		await expect(profile.getByText('Model routing')).toBeVisible();
		await expect(profile.getByText('local-model', { exact: true })).toBeVisible();
	}
	await profile.getByRole('link', { name: /Edit models/ }).click();
	const setup = page.getByTestId('setup-agent-models');
	// The reviewer has its own model row alongside the six roster agents.
	const rows = setup.getByTestId('setup-agent-row');
	await expect(rows).toHaveCount(ids.length + 1);
	await expect(setup.getByTestId('offline-routes')).toHaveCount(1);
	const reviewer = rows.filter({ has: page.getByLabel('Skeptic model', { exact: true }) });
	await expect(reviewer.getByRole('link', { name: /Review runs/ })).toHaveAttribute('href', '/agents?tab=tasks&agent=%40skeptic');
	await setup.getByRole('button', { name: 'Edit all agents' }).click();
	await expect(setup.getByLabel('Model for every agent')).toBeVisible();
	for (const width of [1440, 820, 390, 320]) {
		await page.setViewportSize({ width, height: 920 });
		expect(await setup.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
		expect(await setup.evaluate(el => el.getBoundingClientRect().right - innerWidth)).toBeLessThanOrEqual(1);
	}
	await setup.getByRole('button', { name: 'Brain fallback order' }).click();
	await expect(setup.getByLabel('Brain fallback', { exact: true })).toBeVisible();
	await setup.getByRole('button', { name: /Remove LM Studio from fallbacks/ }).click();
	await expect(setup.getByTestId('setup-review')).toContainText('6 unsaved changes');
	await setup.getByRole('button', { name: 'Discard', exact: true }).click();
	await expect(setup.getByTestId('offline-routes')).toHaveCount(1);
	await page.reload();
	await expect(setup.getByLabel('Brain model', { exact: true })).toHaveValue('openai:example-model');
	expect(writes).toEqual([]);
});
