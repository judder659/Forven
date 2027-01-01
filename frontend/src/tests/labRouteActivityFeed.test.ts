import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

import LabPage from '../routes/lab/+page.svelte';

const apiMocks = vi.hoisted(() => ({
	getForvenStrategiesQuery: vi.fn(),
	getNowWorking: vi.fn(),
	getPipelineSettings: vi.fn(),
	transitionStage: vi.fn(),
	reviveFromGraveyard: vi.fn(),
	deleteStrategy: vi.fn(),
	batchDeleteStrategies: vi.fn(),
	batchTransitionStrategies: vi.fn(),
	exportStrategyContainer: vi.fn(),
}));

const healthMocks = vi.hoisted(() => ({
	getHealthStatus: vi.fn(),
}));

const lifecycleMocks = vi.hoisted(() => ({
	explainPipeline: vi.fn(),
	getLifecycleEvents: vi.fn(),
}));

const dashboardMocks = vi.hoisted(() => ({
	getLiveFleet: vi.fn(),
	getPaperSummary: vi.fn(),
	getPipelineFunnelReport: vi.fn(),
}));

const probationMocks = vi.hoisted(() => ({
	getProbationBadges: vi.fn(),
	request: vi.fn(),
}));

const realtimeController = vi.hoisted(() => ({
	start: vi.fn(),
	stop: vi.fn(),
	trigger: vi.fn(),
}));

vi.mock('$app/navigation', () => ({
	goto: vi.fn(),
}));

vi.mock('$lib/api', () => apiMocks);
vi.mock('$lib/api/forven', () => healthMocks);
vi.mock('$lib/api/lifecycle', () => lifecycleMocks);
vi.mock('$lib/api/dashboard', () => dashboardMocks);
vi.mock('$lib/api/core', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/core')>()),
	fetchApi: probationMocks.request,
}));
vi.mock('$lib/api/probation', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/probation')>()),
	getProbationBadges: probationMocks.getProbationBadges,
}));
vi.mock('$lib/utils/realtime', () => ({
	createRealtimeRefresh: vi.fn(() => realtimeController),
}));

type MountedComponent = ReturnType<typeof mount>;

async function flush(rounds = 4): Promise<void> {
	for (let i = 0; i < rounds; i += 1) {
		await Promise.resolve();
		await tick();
	}
}

function strategyRow(id: string, status: string, overrides: Record<string, unknown> = {}) {
	return {
		id,
		name: `SOL-SOL_KC69704_PULLBACK_THRUST-${id}`,
		type: 'sol_kc69704_pullback_thrust',
		symbol: 'SOL/USDT',
		timeframe: '4h',
		stage: status,
		status,
		created_at: '2026-09-01T00:00:00+00:00',
		stage_changed_at: '2026-09-08T21:46:34+00:00',
		has_backtest_results: true,
		metrics: { sharpe_ratio: 1.16, total_trades: 420, profit_factor: 1.63, win_rate: 0.38 },
		...overrides,
	};
}

function explainEntry(id: string, overrides: Record<string, unknown> = {}) {
	return {
		id,
		display_id: id,
		name: `SOL-SOL_KC69704_PULLBACK_THRUST-${id}`,
		symbol: 'SOL/USDT',
		timeframe: '4h',
		type: 'sol_kc69704_pullback_thrust',
		stage: 'paper',
		stage_label: 'Paper trading',
		stage_changed_at: '2026-09-08T21:46:34+00:00',
		days_in_stage: 20.8,
		demotion_count: 0,
		status: 'waiting_evidence',
		promotable: false,
		gate_reason: 'Insufficient paper duration: 20/30 days',
		blockers: [],
		next_action: { key: 'wait', label: 'Keep paper trading — forward evidence is still accumulating' },
		next_transition: { to_stage: 'live_graduated', label: 'Paper trading → Live (graduated)', trigger: 'Gated' },
		evidence: { paper: { paper_duration: { current: 20, threshold: 30, unit: 'days' }, paper_trades: { current: 3, threshold: 50, unit: 'trades' } } },
		readiness_steps: [],
		gauntlet: null,
		pending_approval: null,
		last_rejection: null,
		rejections_in_stage: 0,
		...overrides,
	};
}

describe('/lab — the Forge', () => {
	let app: MountedComponent | null = null;
	let target: HTMLDivElement;

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
		apiMocks.getPipelineSettings.mockResolvedValue({ graveyard_strategy_limit_mode: 'capped', graveyard_strategy_limit: 500 });
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) => {
			if (status === 'paper') {
				return [strategyRow('S07681', 'paper'), strategyRow('S07699', 'paper', { type: 'sol_kc69832_thrust_swingmid' })];
			}
			if (status === 'archived') {
				return [
					strategyRow('S11167', 'archived', {
						type: 'tbcc_sol_1h',
						stage_changed_at: '2026-09-29T15:39:32+00:00',
						notes: 'Retired from quick_screen to archived by gauntlet_sweep. Reason: Failure transition quick_screen -> archived by gauntlet_sweep. Trigger: Gauntlet failed_gate: profit_factor 0.00 < 1.05.',
					}),
				];
			}
			return [];
		});
		apiMocks.getNowWorking.mockResolvedValue([
			{
				strategy_id: 'S12345',
				name: 'Testing cycle completed',
				stage: 'quick_screen',
				since: '2026-03-21T18:00:00Z',
				current_task: {
					type: 'forven-testing-cycle',
					status: 'running',
					started_at: '2026-03-21T18:00:00Z',
					stalled: false,
				},
			},
		]);
		healthMocks.getHealthStatus.mockResolvedValue({
			components: [
				{ name: 'scheduler', state: 'green', last_seen: '2026-04-23T17:00:00Z', message: 'ok', component_type: 'service' },
			],
			data_checks: [{ name: 'candle_freshness', passed: false, severity: 'warn', detail: 'No active bots' }],
			overall: 'amber',
			checked_at: '2026-04-23T17:00:00Z',
			monitor_running: true,
		});
		lifecycleMocks.explainPipeline.mockResolvedValue({
			ok: true,
			generated_at: '2026-09-29T16:34:11+00:00',
			pipeline_preset: 'custom',
			stages: ['quick_screen', 'gauntlet', 'paper', 'live_graduated'],
			counts: { by_stage: {}, by_status: {} },
			truncated: false,
			errors: [],
			strategies: [
				explainEntry('S07681'),
				explainEntry('S07699', {
					status: 'awaiting_operator',
					type: 'sol_kc69832_thrust_swingmid',
					pending_approval: { id: 484, approval_type: 'strategy_dethrone_recommendation', requested_status: 'archived', reason: null, at: null },
				}),
			],
		});
		lifecycleMocks.getLifecycleEvents.mockResolvedValue([
			{
				id: '1',
				strategy_id: 'S10869',
				from_state: 'backtesting',
				to_state: 'paper',
				actor: 'system',
				reason: null,
				idempotency_key: null,
				created_at: '2026-09-27T03:30:00+00:00',
				owner_from: null,
				owner_to: null,
				details_json: null,
			},
		]);
		dashboardMocks.getPipelineFunnelReport.mockImplementation(async (days: number) => ({
			period_days: days,
			stage_counts: { archived: 10031, rejected: 1033, paper: 2, prebuilt: 5 },
			total_strategies: 11071,
			flows: [
				{ from_state: 'quick_screen', to_state: 'archived', count: days === 1 ? 100 : 700 },
				{ from_state: 'quick_screen', to_state: 'gauntlet', count: days === 1 ? 7 : 95 },
			],
			gate_rejections: [],
			timeout_count: 0,
			backtest_results_count: 60193,
			heartbeat_alert: false,
		}));
		dashboardMocks.getPaperSummary.mockResolvedValue({
			sessions: [
				{ session_id: 'a', strategy_id: 'S07681', strategy_name: 'S07681', symbol: 'SOL/USDT', timeframe: '4h', status: 'position_open', closed_count: 3, open_count: 1, realized_pnl_usd: -11.21, win_rate_pct: 66.7, close_reasons: {} },
			],
			totals: { session_count: 2, closed_count: 7, open_count: 2, realized_pnl_usd: -117.2, win_rate_pct: 42.9, close_reasons: {} },
			include_deployed: false,
			timestamp: '2026-09-29T16:38:42+00:00',
		});
		dashboardMocks.getLiveFleet.mockResolvedValue({ generated_at: '', stale_after_seconds: 1800, strategies: [], live_bots_armed: 0, realized: {}, recent_fills: [], capacity: null });
		probationMocks.getProbationBadges.mockResolvedValue({});
		realtimeController.start.mockClear();
		realtimeController.stop.mockClear();
	});

	afterEach(() => {
		if (app) {
			unmount(app);
			app = null;
		}
		target.remove();
		vi.clearAllMocks();
		vi.unstubAllGlobals();
	});

	it('selects a page before all matching rows and reviews the frozen IDs before deleting', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? Array.from({ length: 101 }, (_, i) => strategyRow('S' + (i + 1), status)) : []);
		app = mount(LabPage, { target });
		await flush();
		target.querySelector<HTMLInputElement>('input[aria-label="Select all strategies on this page"]')!.click();
		await flush();
		expect(target.textContent).toContain('100 selected');
		const click = (name: string) => Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === name)!.click();
		click('Select all 101 matching');
		await flush();
		expect(target.textContent).toContain('101 selected · 1 off this page');
		click('Delete');
		await flush();
		expect(target.querySelector('[role=dialog]')?.textContent).toContain('S101');
		click('Cancel');
		await flush();
		expect(apiMocks.batchDeleteStrategies).not.toHaveBeenCalled();
	});

	it('sends one reviewed Gauntlet batch and reports the held paper stay', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? [strategyRow('S1', status), strategyRow('S2', status)] : []);
		apiMocks.batchTransitionStrategies.mockResolvedValueOnce({
			ok: false, transitioned: ['S1'], failed: [{ id: 'S2', error: 'The selected stage changed.' }],
		});
		const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
		vi.stubGlobal('confirm', confirm);
		app = mount(LabPage, { target });
		await flush();
		target.querySelector<HTMLInputElement>('input[aria-label="Select all strategies on this page"]')!.click();
		await flush();
		const menu = target.querySelector<HTMLSelectElement>('select[aria-label="Move selected strategies to stage"]')!;
		for (const proceed of [false, true]) {
			menu.value = 'backtesting';
			menu.dispatchEvent(new Event('change', { bubbles: true }));
			await flush();
			expect(apiMocks.batchTransitionStrategies).toHaveBeenCalledTimes(proceed ? 1 : 0);
		}
		expect(confirm.mock.calls[0][0]).toContain('restarts validation');
		expect(confirm.mock.calls[0][0]).toContain('fresh confirmation dates');
		const stay = { stage: 'paper', stage_changed_at: '2026-09-08T21:46:34+00:00' };
		expect(apiMocks.batchTransitionStrategies).toHaveBeenCalledWith(
			expect.arrayContaining(['S1', 'S2']), 'backtesting', expect.any(String), { S1: stay, S2: stay }, true,
		);
		expect(apiMocks.transitionStage).not.toHaveBeenCalled();
		await vi.waitFor(() => expect(target.textContent).toContain('Confirmed 1 of 2'));
		expect(target.textContent).toContain('S2 · The selected stage changed.');
	});

	it('keeps partial archive failures visible after refreshing the strategy rows', async () => {
		apiMocks.batchTransitionStrategies.mockResolvedValueOnce({
			ok: false, transitioned: ['S07681'], failed: [{ id: 'S07699', error: 'Strategy has an open position.' }],
		});
		app = mount(LabPage, { target });
		await flush();
		target.querySelector<HTMLInputElement>('input[aria-label="Select all strategies on this page"]')!.click();
		await flush();
		const archive = () => [...target.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === 'Archive')!;
		archive().click();
		await flush();
		const dialog = target.querySelector('[role="dialog"]')!;
		[...dialog.querySelectorAll('button')].find((b) => b.textContent?.trim() === 'Archive')!.click();
		await vi.waitFor(() => expect(apiMocks.batchTransitionStrategies).toHaveBeenCalledTimes(1));
		await flush(12);
		expect(target.textContent).toContain('Archived 1 strategy. 1 failed.');
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('S07699: Strategy has an open position.');
	});

	it('archives confirmed strategies in batches supported by the server', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? Array.from({ length: 501 }, (_, i) => strategyRow(`S${i + 1}`, status)) : []);
		apiMocks.batchTransitionStrategies
			.mockImplementationOnce(async (ids) => ({ transitioned: ids, failed: [] }))
			.mockRejectedValueOnce(new Error('Connection interrupted.'));
		app = mount(LabPage, { target });
		await flush();
		target.querySelector<HTMLInputElement>('input[aria-label="Select all strategies on this page"]')!.click();
		await flush();
		const clickNamed = (container: Element, name: string) => [...container.querySelectorAll('button')]
			.find((button) => button.textContent?.trim() === name)!.click();
		clickNamed(target, 'Select all 501 matching');
		await flush();
		clickNamed(target, 'Archive');
		await flush();
		clickNamed(target.querySelector('[role="dialog"]')!, 'Archive');
		await vi.waitFor(() => expect(apiMocks.batchTransitionStrategies).toHaveBeenCalledTimes(2));
		await flush(12);
		expect(apiMocks.batchTransitionStrategies.mock.calls.map(([ids]) => ids.length)).toEqual([500, 1]);
		expect(target.textContent).toContain('Archived 500 strategies.');
		expect(target.textContent).toContain('Archive paused after checking 500 of 501.');
	});

	it('reviews each shared-pool offer before batch confirmation and sends only the displayed terms', async () => {
		const ids = ['S1', 'S2', 'S3'];
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? ids.map(id => strategyRow(id, status)) : []);
		const submitted: Record<string, unknown> = {};
		probationMocks.request.mockImplementation(async (path: string, options?: RequestInit) => {
			const [, , , id, action] = path.split('/');
			if (action === 'start') {
				submitted[id] = JSON.parse(String(options?.body));
				if (id === 'S2') throw new Error('Trial terms changed');
				return {};
			}
			const fit = {
				strategy_id: id, terms: `terms-${id}`, strategy_version: 'v1', account_scope: 'wallet-alias',
				fit: 'trial_fits', asset: 'BTC', recommended_tier_pct: id === 'S1' ? 25 : 75,
				equity_usd: 3000, normal_notional_usd: 60,
			};
			if (action === 'trial-fit') return id === 'S3' ? { ...fit, terms: 'changed' } : fit;
			return {
				strategy_id: id, shared_pool_active: true, stage: 'paper', in_probation: false,
				ladder: { start_size_pct: 25 },
				entry: {
					strategy_id: id, eligible: true, version: `evidence-${id}`, trial_offer: fit,
					checks: [{ key: 'robustness', ok: true, passed_tests: ['walk_forward'] }],
					confirmation: { matched: 5 }, need_trades: 5, failing: [],
				},
			};
		});
		app = mount(LabPage, { target });
		await flush();
		target.querySelector<HTMLInputElement>('input[aria-label="Select all strategies on this page"]')!.click();
		await flush();
		const menu = target.querySelector<HTMLSelectElement>('select[aria-label="Move selected strategies to stage"]')!;
		menu.value = 'probation';
		menu.dispatchEvent(new Event('change', { bubbles: true }));
		await vi.waitFor(() => expect(target.querySelector('dialog')).toBeTruthy());
		const dialog = target.querySelector('dialog')!;
		expect(dialog.textContent).toContain('S1 · BTC · 25%');
		expect(dialog.textContent).toContain('S2 · BTC · 75%');
		expect(dialog.textContent).not.toContain('S3');
		expect(submitted).toEqual({});
		const phrase = dialog.querySelector<HTMLInputElement>('[data-testid="typed-confirm-phrase"]')!;
		phrase.value = 'PROBATION';
		phrase.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();
		dialog.querySelector<HTMLButtonElement>('[data-testid="typed-confirm-submit"]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('1 did not start'));
		expect(submitted).toEqual({
			S1: { confirm: 'PROBATION', terms: 'terms-S1', evidence_version: 'evidence-S1' },
			S2: { confirm: 'PROBATION', terms: 'terms-S2', evidence_version: 'evidence-S2' },
		});
		expect(apiMocks.transitionStage).not.toHaveBeenCalled();
		expect(apiMocks.batchTransitionStrategies).not.toHaveBeenCalled();
	});

	it('shows backtest performance next to realized results and sorts missing values last in both directions', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? [
				strategyRow('S3', status, { metrics: {}, has_backtest_results: false }),
				strategyRow('S2', status, { metrics: { total_return_pct: -0.023, win_rate: 0.38, total_trades: 42, max_drawdown_pct: 0.064, sharpe_ratio: -0.63, profit_factor: 0.86 } }),
				strategyRow('S1', status, { metrics: { total_return_pct: 0.135, win_rate: 0.57, total_trades: 119, max_drawdown_pct: 0.105, sharpe_ratio: 1.68, profit_factor: 1.92 } }),
			] : []);
		app = mount(LabPage, { target });
		await flush();
		const cell = (id: string, field: string) => target.querySelector(
			`[data-strategy-id="${id}"] [data-performance="${field}"]`,
		)?.textContent?.trim();
		expect(target.querySelector('thead')?.textContent).toContain('Realized P&L');
		expect(cell('S1', 'return')).toBe('13.5%');
		expect(cell('S1', 'sharpe')).toBe('1.68');
		expect(cell('S1', 'drawdown')).toBe('10.5%');
		expect(cell('S1', 'win_rate')).toBe('57%');
		expect(cell('S1', 'trades')).toBe('119');
		expect(cell('S1', 'profit_factor')).toBe('1.92');
		expect(cell('S2', 'return')).toBe('−2.3%');
		expect(cell('S3', 'return')).toBe('—');
		const ids = () => Array.from(target.querySelectorAll('tbody tr[data-strategy-id]'), el => el.getAttribute('data-strategy-id'));
		const sort = target.querySelector<HTMLButtonElement>('th [data-sort="return"]')!;
		sort.click();
		await flush();
		expect(ids()).toEqual(['S1', 'S2', 'S3']);
		sort.click();
		await flush();
		expect(ids()).toEqual(['S2', 'S1', 'S3']);
		const more = Array.from(target.querySelectorAll('button')).find(el => el.textContent?.trim() === 'More metrics')!;
		more.click();
		await flush();
		expect(target.querySelector('thead')?.textContent).toContain('CAGR');
		expect(cell('S1', 'return')).toBe('13.5%');
		expect(ids()).toEqual(['S2', 'S1', 'S3']);
	});

	it('compares compounding and trade pace over the measured period, separately from totals', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? [
				strategyRow('LONG', status, { metrics: { total_return_pct: 0.21, total_trades: 48, backtest_months: 24, start_date: '2024-01-01', end_date: '2025-12-31' } }),
				strategyRow('FAST', status, { metrics: { total_return_pct: 0.12, total_trades: 36, backtest_months: 12, start_date: '2025-01-01', end_date: '2025-12-31' } }),
				strategyRow('BRIEF', status, { metrics: { total_return_pct: 0.44, total_trades: 3, backtest_months: 0.8, annualized_return_pct: 201 } }),
			] : []);
		app = mount(LabPage, { target });
		await flush();
		const cell = (id: string, field: string) => target.querySelector(
			`[data-strategy-id="${id}"] [data-performance="${field}"]`,
		)?.textContent?.trim();
		expect(cell('LONG', 'cagr')).toBe('10.0%');
		expect(cell('LONG', 'return')).toBe('21.0%');
		expect(cell('LONG', 'trades_per_month')).toBe('2.0');
		expect(cell('LONG', 'trades')).toBe('48');
		expect(cell('LONG', 'months')).toContain('24.0 mo');
		expect(cell('LONG', 'months')).toContain('2024-01-01');
		expect(cell('LONG', 'months')).toContain('2025-12-31');
		expect(cell('BRIEF', 'cagr')).toBe('—');
		expect(cell('BRIEF', 'trades_per_month')).toBe('—');
		expect(cell('BRIEF', 'months')).toContain('Short');
		const ids = () => Array.from(target.querySelectorAll('tbody tr[data-strategy-id]'), el => el.getAttribute('data-strategy-id'));
		for (const field of ['cagr', 'trades_per_month']) {
			const sort = target.querySelector<HTMLButtonElement>(`th [data-sort="${field}"]`)!;
			sort.click();
			await flush();
			expect(ids()).toEqual(['FAST', 'LONG', 'BRIEF']);
			sort.click();
			await flush();
			expect(ids()).toEqual(['LONG', 'FAST', 'BRIEF']);
		}
	});

	it('compares only the same UTC calendar dates and clears the filter without losing the sort', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'paper' ? [
				strategyRow('FIRST', status, { metrics: { total_return_pct: 0.2, total_trades: 45, start_date: '2024-01-01', end_date: '2024-12-31' } }),
				strategyRow('SECOND', status, { metrics: { total_return_pct: 0.1, total_trades: 50, start_date: '2024-01-01', end_date: '2024-12-31' } }),
				strategyRow('OTHER', status, { metrics: { total_return_pct: 0.3, total_trades: 90, start_date: '2025-01-01', end_date: '2025-12-31' } }),
				strategyRow('UNKNOWN', status, { metrics: { total_return_pct: 0.4, total_trades: 40 } }),
			] : []);
		app = mount(LabPage, { target });
		await flush();
		const ids = () => Array.from(target.querySelectorAll('tbody tr[data-strategy-id]'), el => el.getAttribute('data-strategy-id'));
		target.querySelector<HTMLButtonElement>('[data-sort="cagr"]')!.click();
		await flush();
		expect(ids()).toEqual(['OTHER', 'FIRST', 'SECOND', 'UNKNOWN']);
		expect(target.querySelector('[data-strategy-id="UNKNOWN"] [data-compare-dates]')).toBeNull();
		target.querySelector<HTMLButtonElement>('[data-strategy-id="FIRST"] [data-compare-dates]')!.click();
		await flush();
		expect(ids()).toEqual(['FIRST', 'SECOND']);
		const clear = target.querySelector<HTMLButtonElement>('[aria-label="Clear backtest date filter"]')!;
		expect(clear.textContent).toContain('2024-01-01 – 2024-12-31');
		clear.click();
		await flush();
		expect(ids()).toEqual(['OTHER', 'FIRST', 'SECOND', 'UNKNOWN']);
	});

	it('shows the engine: now-working work and system health', async () => {
		app = mount(LabPage, { target });
		await flush();

		expect(apiMocks.getNowWorking).toHaveBeenCalledTimes(1);
		const engine = target.querySelector('[data-testid="forge-engine"]');
		const healthChip = target.querySelector('[data-testid="forge-health-chip"]');
		const nowWorking = target.querySelector('[data-testid="forge-now-working-chip"]');
		expect(engine?.textContent).toContain('Testing cycle completed');
		expect(engine?.textContent).toContain('Testing cycle');
		expect(healthChip?.textContent).toContain('System health');
		expect(healthChip?.textContent).toContain('Degraded');
		expect(healthChip?.textContent).toContain('1 issue');
		expect(nowWorking?.textContent).toContain('1 active');
		expect(target.textContent).not.toContain('Failed to load active work');
	});

	it('keeps search and filters above the strategy table', async () => {
		app = mount(LabPage, { target });
		await flush();

		const search = target.querySelector('input[placeholder="Search name, symbol, timeframe, id…"]');
		const table = target.querySelector('table');
		expect(search).not.toBeNull();
		expect(table).not.toBeNull();
		expect(Boolean(search!.compareDocumentPosition(table!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
	});

	it('draws the pipeline from the rows and the funnel report, never from scratch rows', async () => {
		app = mount(LabPage, { target });
		await flush();

		const paper = target.querySelector('[data-testid="forge-stage-paper"]');
		const quick = target.querySelector('[data-testid="forge-stage-quick_screen"]');
		const graveyard = target.querySelector('[data-testid="forge-stage-graveyard"]');
		expect(paper?.textContent).toContain('2');
		// 5 'prebuilt' creator rows in stage_counts must not surface as quick-screen strategies.
		expect(quick?.textContent).toContain('0');
		expect(quick?.textContent).toContain('107 screened');
		expect(graveyard?.textContent).toContain('11,064');
		expect(target.querySelector('[data-testid="forge-headline"]')?.textContent).toContain('screened 107 ideas');
	});

	it('explains each strategy and lists what needs the operator', async () => {
		app = mount(LabPage, { target });
		await flush();

		const needsYou = target.querySelector('[data-testid="forge-needs-you"]');
		await vi.waitFor(() => expect(needsYou?.textContent).toContain('SOL Thrust Swingmid'));
		const review = Array.from(needsYou?.querySelectorAll('a') ?? []).find((a) => a.textContent?.includes('Decide'));
		expect(review?.getAttribute('href')).toBe('/agents?decision=484#decisions');

		const row = target.querySelector('tr[data-strategy-id="S07681"]');
		expect(row?.textContent).toContain('SOL Pullback Thrust');
		await vi.waitFor(() => expect(row?.textContent).toContain('Gathering evidence'));
		expect(row?.textContent).toContain('20/30');
		// Paper P&L sits in its own book, labelled as such.
		expect(row?.textContent).toContain('paper');
		expect(row?.textContent).toContain('−$11');
	});

	it('opens the detail drawer from a row and shows where the strategy stands', async () => {
		app = mount(LabPage, { target });
		await flush();

		const cell = target.querySelector('tr[data-strategy-id="S07681"] td:nth-child(3)') as HTMLElement;
		cell.click();
		await flush();

		const peek = target.ownerDocument.querySelector('[data-testid="forge-peek"]');
		expect(peek?.textContent).toContain('Where it stands');
		await vi.waitFor(() => expect(peek?.textContent).toContain('Keep paper trading'));
	});

	it('explains graveyard deaths by cause', async () => {
		app = mount(LabPage, { target });
		await flush();

		const tab = Array.from(target.querySelectorAll('button')).find((b) => b.textContent?.trim().startsWith('Graveyard'));
		tab?.click();
		await vi.waitFor(() => expect(target.querySelector('tr[data-strategy-id="S11167"]')).not.toBeNull());

		const row = target.querySelector('tr[data-strategy-id="S11167"]');
		expect(row?.textContent).toContain('Missed quick-screen bars');
		expect(row?.textContent).toContain('profit_factor 0.00 < 1.05');
		expect(row?.textContent).toContain('Quick screen');
	});

	it('retries instead of showing Not assessed when the gate explainer fails on load', async () => {
		vi.useFakeTimers();
		try {
			const good = await lifecycleMocks.explainPipeline();
			lifecycleMocks.explainPipeline.mockReset();
			lifecycleMocks.explainPipeline
				.mockRejectedValueOnce(new Error('The operation was aborted due to timeout'))
				.mockResolvedValueOnce(good);

			app = mount(LabPage, { target });
			await flush();

			const row = target.querySelector('tr[data-strategy-id="S07681"]');
			expect(row?.textContent).toContain('Retrying gates…');
			expect(row?.textContent).not.toContain('Not assessed');

			await vi.advanceTimersByTimeAsync(5_000);
			await flush();

			expect(lifecycleMocks.explainPipeline).toHaveBeenCalledTimes(2);
			expect(row?.textContent).toContain('Gathering evidence');
		} finally {
			vi.useRealTimers();
		}
	});

	it('keeps a shared-capital entry hold visible alongside an existing live position', async () => {
		const hold = 'Shared capital approval held (account_unverified)';
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'live_graduated' ? [strategyRow('S12276', status)] : [],
		);
		lifecycleMocks.explainPipeline.mockResolvedValue({
			...await lifecycleMocks.explainPipeline(),
			strategies: [explainEntry('S12276', {
				stage: 'live_graduated', pipeline_stage: 'live_graduated', status: 'live',
				gate_reason: hold, evidence: { live_entry_block: hold },
			})],
		});
		dashboardMocks.getLiveFleet.mockResolvedValue({
			...await dashboardMocks.getLiveFleet(),
			strategies: [{ strategy_id: 'S12276', state: 'in_position', open_trade_ids: ['trade-1'] }],
		});
		app = mount(LabPage, { target });
		await flush(8);

		const row = target.querySelector('tr[data-strategy-id="S12276"]');
		expect(row?.textContent).toContain('New entries held');
		expect(row?.textContent).toContain('Shared capital account unverified');
		expect(row?.querySelector(`[title="${hold}"]`)).not.toBeNull();
		expect(row?.textContent).toContain('In position');
		expect(row?.textContent).not.toContain('Probation');
		expect(target.querySelector('[data-testid="forge-stage-live_graduated"]')?.textContent).toContain('1 held');
	});

	it('counts probation strategies from their badges while the gate explainer loads', async () => {
		apiMocks.getForvenStrategiesQuery.mockImplementation(async ({ status }: { status: string }) =>
			status === 'live_graduated' ? [strategyRow('S12276', 'live_graduated'), strategyRow('S19944', 'live_graduated')] : [],
		);
		probationMocks.getProbationBadges.mockResolvedValue({ S19944: { state: 'probation', size_pct: 25 } });
		lifecycleMocks.explainPipeline.mockReturnValue(new Promise(() => {}));

		app = mount(LabPage, { target });
		await flush(8);

		const count = (stage: string) =>
			target.querySelector(`[data-testid="forge-stage-${stage}"] .font-plex-mono.text-\\[26px\\]`)?.textContent?.trim();
		expect(count('probation')).toBe('1');
		expect(count('live_graduated')).toBe('1');
	});

	it('picks up the rebuilt gates when the backend served its cached copy', async () => {
		vi.useFakeTimers();
		try {
			const good = await lifecycleMocks.explainPipeline();
			lifecycleMocks.explainPipeline.mockReset();
			lifecycleMocks.explainPipeline
				.mockResolvedValueOnce({ ...good, cache: { age_seconds: 90, refreshing: true } })
				.mockResolvedValue({ ...good, cache: { age_seconds: 0, refreshing: false } });

			app = mount(LabPage, { target });
			await flush();
			expect(lifecycleMocks.explainPipeline).toHaveBeenCalledTimes(1);

			await vi.advanceTimersByTimeAsync(15_000);
			await flush();
			expect(lifecycleMocks.explainPipeline).toHaveBeenCalledTimes(2);

			await vi.advanceTimersByTimeAsync(15_000);
			await flush();
			expect(lifecycleMocks.explainPipeline).toHaveBeenCalledTimes(2);
		} finally {
			vi.useRealTimers();
		}
	});
});
