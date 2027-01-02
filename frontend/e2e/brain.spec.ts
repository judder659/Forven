import { expect, test } from 'playwright/test';

test('Brain connects the last response, delegated work and notes without starting a cycle', async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', route => route.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	const errors: string[] = [];
	const unexpected: string[] = [];
	page.on('pageerror', e => errors.push(e.message));

	const stamp = (minutes: number) => new Date(Date.now() - minutes * 60000).toISOString();
	const memory = {
		body: 'Focus on uncorrelated entries for the 4h portfolio.\n\nKeep the delayed-entry comparison separate from the primary test.',
		revision: 'r1', updated_by: 'brain', updated_at: stamp(15), char_count: 119, cap: 2000,
	};
	const jobs = [
		['Compare immediate and delayed entries', 'strategy-developer', 'running'],
		['Validate the breakout candidate on NEAR/USDT', 'simulation-agent', 'pending'],
		['Review correlated exposure across the portfolio', 'risk-manager', 'done'],
		['Investigate missing candles on SOL/USDT', 'quant-researcher', 'blocked'],
		['Check the latest data import', 'full-stack-engineer', 'failed'],
		['Review the previous cycle', 'brain', 'done'],
	].map(([title, agent_id, status], i) => ({
		id: 26 + i, title, agent_id, status, created_at: stamp(3 + i * 5),
		display_id: 'T000' + (26 + i), strategy_id: i === 1 ? 'S00263' : null,
		error: status === 'failed' ? 'Dataset unavailable.' : null,
	}));
	const response = 'I assigned a delayed-entry comparison to Strategy Developer. Simulation Agent will check the breakout candidate on a second market.';
	const decision = {
		id: 72, cycle_id: 'B0072', situation_summary: '[scheduler] Review pipeline and identify gaps.', decision: { source: 'scheduler' },
		outcome_display: 'pending', linked_task_count: 2, created_at: stamp(4),
		action_taken: JSON.stringify({ response, tool_calls: [{ tool: 'assign_task', summary: 'Created a comparison' }] }),
	};
	const prior = { ...decision, id: 71, cycle_id: 'B0071', linked_task_count: 0, outcome_display: 'no_action',
		created_at: stamp(90), action_taken: JSON.stringify({ response: 'No further changes were needed.' }) };
	const overview = {
		memory, status: {
			enabled: true, running_cycles: 0, pending_cycles: 0, provider: 'openai', model_id: 'example-model', last_cycle: decision,
			schedules: [{ id: 'daily', enabled: true, name: 'Pipeline review', schedule_type: 'interval', schedule_expr: '3600000', next_run_at: stamp(-56) }],
		},
		stats: { active_tasks: 4, decisions: 72, pending_approvals: 1 },
		attention: [
			{ severity: 'warning', title: '1 approval is waiting', detail: 'Review a new candidate.', href: '/agents#decisions', action_label: 'Review approvals' },
			{ severity: 'warning', title: 'A data check is blocked', detail: 'Missing candles.', href: '/agents?tab=tasks&status=blocked', action_label: 'Inspect blocked' },
		],
		recent_tasks: jobs, active_tasks: jobs.filter(job => job.status !== 'done'), repeated_failures: [],
		activity: [{ id: 1, level: 'info', source: 'brain', message: 'Cycle completed with two assignments.', created_at: stamp(3) }],
	};
	await page.route('**/api/brain/**', route => {
		const url = new URL(route.request().url());
		const fixtures: Record<string, unknown> = {
			'/api/brain/overview': overview,
			'/api/brain/memory': memory,
			'/api/brain/memory/history': { history: [{ id: 1, mutation_type: 'replace', mutated_at: stamp(15), mutated_by: 'brain', before_excerpt: 'Review the portfolio.' }] },
			'/api/brain/decisions': { items: [decision, prior], total: 2 },
			'/api/brain/decisions/72': { ...decision, linked_tasks: jobs.slice(0, 2) },
		};
		if (route.request().method() !== 'GET' || url.pathname === '/api/brain/recall') {
			unexpected.push(url.pathname);
			return route.abort();
		}
		return url.pathname in fixtures ? route.fulfill({ json: fixtures[url.pathname] }) : route.continue();
	});
	const brain = page.getByTestId('brain-page');
	const tab = (name: string) => brain.getByRole('tab', { name });
	async function fits() {
		expect(await brain.evaluate(el => Math.max(el.scrollWidth - el.clientWidth, el.getBoundingClientRect().right - innerWidth))).toBeLessThanOrEqual(1);
	}
	await page.setViewportSize({ width: 1440, height: 980 });
	await page.goto('/brain');
	await expect(brain.getByText(response, { exact: true })).toBeVisible();
	await fits();
	const tasks = brain.getByRole('region', { name: 'Brain tasks' });
	await tasks.getByRole('button', { name: 'Running 1' }).click();
	await expect(tasks.getByRole('link', { name: jobs[0].title })).toHaveAttribute('href', '/tasks/T00026?returnTo=%2Fbrain');
	await expect(tasks.getByText(jobs[1].title)).toHaveCount(0);
	await tasks.getByRole('button', { name: 'Unfinished & failed' }).click();
	await tasks.getByText('View error').click();
	await expect(tasks.getByText('Dataset unavailable.')).toBeVisible();
	await page.setViewportSize({ width: 320, height: 810 });
	await fits();
	await brain.getByRole('link', { name: 'Inspect decision' }).click();
	const drawer = page.getByRole('dialog', { name: 'Decision detail' });
	await expect(drawer).toContainText(response);
	await expect(drawer.getByRole('link', { name: 'T00026' })).toBeVisible();
	expect(await drawer.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
	await page.keyboard.press('Escape');
	await expect(drawer).toHaveCount(0);
	await expect(brain.getByText(/No further changes/)).toBeVisible();
	await fits();
	await brain.getByRole('button', { name: 'Last 24h' }).click();
	await expect(page).toHaveURL(/d_hours=24/);
	await brain.getByRole('button', { name: /B0072/ }).click();
	await expect(drawer.getByRole('link', { name: 'T00026' })).toHaveAttribute('href',
		'/tasks/T00026?returnTo=%2Fbrain%3Ftab%3Ddecisions%26d_hours%3D24%26d_id%3D72');
	await page.route('**/api/pipeline/tasks/T00026/audit', route => route.fulfill({ json: {
		task: jobs[0], audit_log: [], transcript: [], tool_calls: [],
	} }));
	await drawer.getByRole('link', { name: 'T00026' }).click();
	await expect(page.getByTestId('task-page')).toContainText(jobs[0].title);
	await page.getByRole('button', { name: '← Back', exact: true }).click();
	await expect(drawer).toContainText(response);
	await page.keyboard.press('Escape');
	await expect(drawer).toHaveCount(0);
	await expect(brain.getByRole('button', { name: 'Last 24h' })).toHaveAttribute('aria-pressed', 'true');
	await tab('Working Notes').click();
	await brain.getByRole('searchbox', { name: 'Search notes and changes' }).fill('portfolio');
	await expect(brain.locator('[data-testid="current-notes"] mark')).toHaveText('portfolio');
	await fits();
	await tab('Overview').click();
	await expect(brain.getByText(response, { exact: true })).toBeVisible();
	expect(errors).toEqual([]);
	expect(unexpected).toEqual([]);
});
