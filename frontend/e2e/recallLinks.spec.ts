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

test('task detail presents the question, opens an exact tool call and keeps the trace through refresh', async ({ page, request }) => {
	const settings = await request.get('/api/settings');
	const json = { ...await settings.json(), setup_wizard_completed_at: '2026-01-01T00:00:00Z' };
	await page.route('**/api/settings', route => route.fulfill({ json }));
	await page.addInitScript(() => localStorage.setItem('forven.risk_disclaimer.ack', '1'));
	let done = false;
	const question = 'Does a delayed entry remove the effect?';
	const task = {
		id: 26, display_id: 'T00026', title: 'Create a strategy from a new idea (example 66)', agent_id: 'strategy-developer',
		type: 'generate_strategies', assigned_by: 'brain', provider: 'openai', model_id: 'example-model',
		created_at: new Date(Date.now() - 690_000).toISOString(), started_at: new Date(Date.now() - 400_000).toISOString(),
		total_tokens: 113328, cost_status: 'unavailable',
		description: 'Write a trading idea and build a strategy. ' + 'Example protocol. '.repeat(90)
			+ '\n\nResearch question\nDevelop an original mechanism around this question. ' + question
			+ ' Compare a one-bar delay against the immediate entry. Use only locally observable inputs.',
		input_data: { origin_mode: 'autonomous_creation', target_symbol: 'AVAX/USDT', target_timeframe: '4h',
			discovery: { kind: 'explore', comparison_market: 'NEAR/USDT' }, portfolio_coverage: {
				live_count: 37, underrepresented_coins: ['NEAR', 'TRX', 'UNI', 'BTC', 'AVAX'], overcrowded_coins: ['SOL', 'ADA'],
			} },
	};
	const calls = ['list_datasets', 'read_strategy', 'record_hypothesis', 'run_backtest', 'run_backtest'].map((tool_name, i) => ({
		id: i + 1, tool_name, duration_ms: i * 430, created_at: new Date(Date.now() - (5 - i) * 1000).toISOString(),
		input_json: { sample: 'variant-' + i }, output_summary: ['4 datasets', 'Loaded', 'Recorded', '14 trades on AVAX/USDT', '26 trades on NEAR/USDT'][i],
	}));
	await page.route('**/api/pipeline/tasks/T00026/audit', route => route.fulfill({ json: {
		task: { ...task, status: done ? 'done' : 'running', pending_call_ids: done ? [] : ['receipt-123456789'],
			output_data: done ? { response: 'Comparison complete.' } : null },
		tool_calls: calls, audit_log: [{ event: 'run_started', reason: 'Operator request' }],
		transcript: [{ id: 1, role: 'user', content: task.description }],
	} }));
	const errors: string[] = [];
	page.on('pageerror', err => errors.push(err.message));
	await page.setViewportSize({ width: 1440, height: 980 });
	await page.goto('/tasks/T00026');
	const detail = page.getByTestId('task-page');
	const section = (name: RegExp) => detail.getByRole('navigation').getByRole('button', { name });
	await expect(detail.getByText(question, { exact: true })).toBeVisible();
	await expect(detail.getByText('NEAR/USDT', { exact: true })).toBeVisible();
	await expect(detail.getByText(/Example protocol/)).not.toBeVisible();
	await expect(detail.getByText(/receipt-123456789/)).not.toBeVisible();
	const fourth = detail.getByRole('button', { name: /#4 run_backtest/ });
	await expect(fourth).toContainText('1.3s');
	await fourth.click();
	const trace = detail.getByTestId('task-trace');
	await expect(trace.getByTestId('trace-step-4')).toHaveAttribute('aria-expanded', 'true');
	await expect(trace.getByTestId('trace-step-4')).toContainText('1.3s');
	await trace.getByRole('searchbox').fill('variant-3');
	await expect(trace.getByText('1 of 5')).toBeVisible();
	done = true;
	await detail.getByRole('button', { name: 'Refresh' }).click();
	await expect(detail.getByText('done', { exact: true })).toBeVisible();
	await expect(trace.getByTestId('trace-step-4')).toHaveAttribute('aria-expanded', 'true');
	await expect(trace.getByRole('searchbox')).toHaveValue('variant-3');
	await page.setViewportSize({ width: 320, height: 810 });
	for (const name of [/Tool Calls/, /Transcript/, /Audit Log/, /Run Data/, /Raw JSON/, /Overview/]) {
		await section(name).click();
		await expect(section(name)).toHaveAttribute('aria-pressed', 'true');
		expect(await detail.evaluate(el => Math.max(el.scrollWidth - el.clientWidth, el.getBoundingClientRect().right - innerWidth))).toBeLessThanOrEqual(1);
	}
	await expect(detail.getByText('Comparison complete.')).toBeVisible();
	await detail.getByText('Original instructions').click();
	await expect(detail.getByText(/Example protocol/)).toBeVisible();
	expect(errors).toEqual([]);
});
