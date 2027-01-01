import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const apiMocks = vi.hoisted(() => ({
	deleteResult: vi.fn(),
	getDatasets: vi.fn(),
	getJob: vi.fn(),
	getPipelineSettings: vi.fn(),
	getResult: vi.fn(),
	getResultChartContext: vi.fn(),
	getPrebuiltStrategies: vi.fn(),
	getStrategyContainer: vi.fn(),
	strategyMarkets: vi.fn(),
	strategyParamHeatmap: vi.fn(),
	submitBacktest: vi.fn(),
	submitOptimization: vi.fn(),
}));

const backtestingMocks = vi.hoisted(() => ({
	getHoldoutSummary: vi.fn(),
	getRobustnessResult: vi.fn(),
	getStrategyOpenPosition: vi.fn(),
	runCostStressRobustness: vi.fn(),
	runMonteCarloRobustness: vi.fn(),
	runParamJitterRobustness: vi.fn(),
	runRegimeSplitRobustness: vi.fn(),
	runWalkForwardRobustness: vi.fn(),
	submitWalkForwardRobustness: vi.fn(),
	updateStrategyDefaultParams: vi.fn(),
}));

const lifecycleMocks = vi.hoisted(() => ({
	explainStrategy: vi.fn(),
	getGauntletStatus: vi.fn(),
	getPaperLiveReadiness: vi.fn(),
	getPipelineConfig: vi.fn(),
	getPromotionReadiness: vi.fn(),
	getStrategyExecutionGrowth: vi.fn(),
	runTimeframeSweep: vi.fn(),
}));

const paperMocks = vi.hoisted(() => ({
	closePaperPosition: vi.fn(),
}));

const appMocks = vi.hoisted(() => {
	const page = {
		params: { id: 'S0001' },
		url: new URL('http://localhost/lab/strategy/S0001'),
	};
	return { goto: vi.fn(), pageValue: page, subscribers: new Set<(value: typeof page) => void>() };
});

const toastMocks = vi.hoisted(() => ({
	addToast: vi.fn(),
	trackProcess: vi.fn(),
	trackedProcesses: (() => {
		type Subscriber<T> = (value: T) => void;
		let value: unknown[] = [];
		const subscribers = new Set<Subscriber<unknown[]>>();
		return {
			subscribe(callback: Subscriber<unknown[]>) {
				callback(value);
				subscribers.add(callback);
				return () => subscribers.delete(callback);
			},
			set(nextValue: unknown[]) {
				value = nextValue;
				for (const subscriber of subscribers) {
					subscriber(value);
				}
			},
		};
	})(),
}));

vi.mock('$lib/api', () => apiMocks);
vi.mock('$lib/api/strategies', () => ({
	getPrebuiltStrategies: apiMocks.getPrebuiltStrategies,
}));
vi.mock('$lib/api/backtesting', () => backtestingMocks);
vi.mock('$lib/api/lifecycle', () => lifecycleMocks);
vi.mock('$lib/api/paper', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/paper')>()),
	closePaperPosition: paperMocks.closePaperPosition,
}));
vi.mock('$lib/stores/processTracker', () => ({
	addToast: toastMocks.addToast,
	trackProcess: toastMocks.trackProcess,
	trackedProcesses: toastMocks.trackedProcesses,
}));
vi.mock('$app/navigation', () => ({
	goto: appMocks.goto,
}));
vi.mock('$app/stores', () => ({
	page: {
		subscribe(callback: (value: typeof appMocks.pageValue) => void) {
			callback(appMocks.pageValue);
			appMocks.subscribers.add(callback);
			return () => appMocks.subscribers.delete(callback);
		},
	},
}));
// lightweight-charts needs a real canvas 2D context, which jsdom lacks — stub the
// chart component so Overview cards that render it (e.g. Strategy Growth) mount.
vi.mock('$lib/components/EquityChart.svelte', async () => {
	const module = await import('./stubs/EquityChartStub.svelte');
	return { default: module.default };
});

import StrategyDetailPage from '../routes/lab/strategy/[id]/+page.svelte';

type MountedComponent = ReturnType<typeof mount>;

const pipelineSettings = {
	version: 1,
	autopilot_enabled: false,
	autopilot_worker_concurrency: 1,
	autopilot_generation_batch_size: 1,
	autopilot_scan_symbol: 'BTC/USDT',
	autopilot_scan_timeframe: '1h',
	promotion_mode: 'quick_screen',
	min_backtest_trades: 20,
	min_sharpe_ratio: 0.5,
	max_drawdown_pct: 40,
	min_profit_factor: 1.2,
	min_paper_days: 0,
	max_paper_divergence_pct: 0,
	min_paper_trades: 0,
	min_paper_sharpe: 0,
	failed_retention_hours: 24,
	ranking_top_n: 10,
	ranking_metric: 'sharpe_ratio',
	backtest_fee_bps: 4.5,
	backtest_slippage_bps: 2,
	created_at: '2026-04-01T00:00:00Z',
	created_by: 'brain',
};

const pipelineThresholds = {
	quick_screen: {},
	gauntlet: {},
	paper: {},
	retirement: {},
	decay: {},
};

const gauntletStatus = {
	ok: true,
	strategy_id: 'S0001',
	workflow_id: null,
	workflow_status: null,
	current_step: null,
	stage: 'gauntlet',
	status: 'gauntlet',
	composite_robustness_score: 50,
	min_robustness_score: 60,
	tests: {
		walk_forward: { result_id: null, status: 'not_started', verdict: null },
		monte_carlo: { result_id: null, status: 'not_started', verdict: null },
		parameter_jitter: { result_id: null, status: 'not_started', verdict: null },
		cost_stress: { result_id: null, status: 'not_started', verdict: null },
		regime_split: { result_id: null, status: 'not_started', verdict: null },
	},
	tests_completed: 0,
	tests_passed: 0,
	tests_total: 5,
	required_tests: ['walk_forward', 'parameter_jitter', 'cost_stress'],
	missing_required: ['walk_forward', 'parameter_jitter', 'cost_stress'],
	pending_paper_approval_id: null,
	ready_for_paper: false,
};

function buildHistoryItem(
	resultId: string,
	overrides: Record<string, unknown> = {},
): Record<string, unknown> {
	const metricOverrides =
		overrides.metrics && typeof overrides.metrics === 'object' ? overrides.metrics as Record<string, unknown> : {};
	const configOverrides =
		overrides.config && typeof overrides.config === 'object' ? overrides.config as Record<string, unknown> : {};
	const { metrics: _ignoredMetrics, config: _ignoredConfig, ...restOverrides } = overrides;
	return {
		result_id: resultId,
		result_type: 'backtest',
		created_at: '2026-03-11T22:14:15Z',
		symbol: 'BTC/USDT',
		timeframe: '1h',
		start_date: '2025-03-11T00:00:00Z',
		end_date: '2026-03-11T00:00:00Z',
		metrics: {
			annualized_return_pct: 7.59,
			total_return_pct: 5.22,
			sharpe_ratio: 0.4,
			max_drawdown_pct: 27.11,
			win_rate: 48.6,
			total_trades: 15,
			profit_factor: 1.12,
			...metricOverrides,
		},
		config: {
			start: '2025-03-11T00:00:00Z',
			end: '2026-03-11T00:00:00Z',
			params: {
				fast: 12,
				slow: 26,
				signal: 9,
			},
			...configOverrides,
		},
		...restOverrides,
	};
}

function buildContainer(
	backtestIds: string[],
	options: {
		optimizations?: Record<string, unknown>[];
		params?: Record<string, unknown>;
		strategyName?: string;
		strategyType?: string;
		configurationType?: string;
	} = {},
): Record<string, unknown> {
	const backtests = backtestIds.map((resultId) => buildHistoryItem(resultId));
	const params = options.params ?? {
		fast: 12,
		slow: 26,
		signal: 9,
	};
	return {
		strategy: {
			id: 'S0001',
			name: options.strategyName ?? 'BTC-MACD-S0001',
			hypothesis_id: 'HYP-001',
			hypothesis_display_id: 'H00001',
			state: 'backtesting',
			type: options.strategyType ?? 'btc_macd_s0001',
			source: 'manual',
			source_ref: null,
			owner: 'brain',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			definition_json: null,
			dataset_hash: null,
			policy_version: 1,
			build_version: null,
			metrics_json: null,
			paper_session_id: null,
			paper_started_at: null,
			last_policy_result_json: null,
			blocked_reason: null,
			model: null,
			model_id: null,
			created_at: '2026-03-01T00:00:00Z',
			updated_at: '2026-03-01T00:00:00Z',
			state_changed_at: null,
			failed_at: null,
			retention_expires_at: null,
		},
		configuration: {
			symbol: 'BTC/USDT',
			timeframe: '1h',
			params,
			type: options.configurationType ?? 'manual',
			owner: 'brain',
			stage: 'backtesting',
		},
		history: {
			all: backtests,
			backtests,
			optimizations: options.optimizations ?? [],
			walk_forward: [],
		},
		execution: {
			trades: [],
			positions: [],
		},
		events: [],
	};
}

function buildResult(
	resultId: string,
	overrides: Record<string, unknown> = {},
): Record<string, unknown> {
	const metricOverrides =
		overrides.metrics && typeof overrides.metrics === 'object' ? overrides.metrics as Record<string, unknown> : {};
	const configOverrides =
		overrides.config && typeof overrides.config === 'object' ? overrides.config as Record<string, unknown> : {};
	const { metrics: _ignoredMetrics, config: _ignoredConfig, ...restOverrides } = overrides;
	return {
		id: resultId,
		result_type: 'backtest',
		strategy_name: 'BTC-MACD-S0001',
		symbol: 'BTC/USDT',
		timeframe: '1h',
		created_at: '2026-03-11T22:14:15Z',
		metrics: {
			annualized_return_pct: 7.59,
			total_return_pct: 5.22,
			sharpe_ratio: 0.4,
			max_drawdown_pct: 27.11,
			win_rate: 48.6,
			total_trades: 15,
			profit_factor: 1.12,
			...metricOverrides,
		},
		config: {
			start: '2025-03-11T00:00:00Z',
			end: '2026-03-11T00:00:00Z',
			params: {
				fast: 12,
				slow: 26,
				signal: 9,
			},
			...configOverrides,
		},
		...restOverrides,
	};
}

function buildRuleBlobDefinition(): Record<string, unknown> {
	return {
		indicators: [
			{
				name: 'MACD_12_26_9',
				type: 'macd',
				params: {
					fast: 12,
					slow: 26,
					signal: 9,
				},
			},
		],
		entry_conditions: [
			{
				condition: 'crosses_above',
				left: 'MACD_12_26_9',
				right: 'MACDs_12_26_9',
			},
		],
		exit_conditions: [
			{
				condition: 'crosses_below',
				left: 'MACD_12_26_9',
				right: 'MACDs_12_26_9',
			},
		],
	};
}

function buildPrebuiltStrategies(
	parameters: Record<string, unknown> = {
		fast: { type: 'number', default: 12, min: 1, max: 50, step: 1 },
		slow: { type: 'number', default: 26, min: 1, max: 100, step: 1 },
		signal: { type: 'number', default: 9, min: 1, max: 20, step: 1 },
		threshold: { type: 'number', default: 0.75, min: 0, max: 1, step: 0.05 },
	},
	options: {
		name?: string;
		api_name?: string;
		description?: string;
	} = {},
): Record<string, unknown> {
	return {
		strategies: [
			{
				name: options.name ?? 'BTC-MACD-S0001',
				api_name: options.api_name ?? 'BTC-MACD-S0001',
				version: '1.0.0',
				description: options.description ?? 'Prebuilt BTC MACD strategy',
				parameters,
			},
		],
	};
}

function buildChartContext(
	resultId: string,
	overrides: Record<string, unknown> = {},
): Record<string, unknown> {
	return {
		result_id: resultId,
		source: 'artifact',
		bars: [
			{ timestamp: '2026-03-10T00:00:00Z', open: 100, high: 105, low: 98, close: 103, volume: 1200 },
			{ timestamp: '2026-03-10T01:00:00Z', open: 103, high: 107, low: 101, close: 106, volume: 1320 },
		],
		entry_markers: [{ timestamp: '2026-03-10T00:00:00Z', price: 101 }],
		exit_markers: [{ timestamp: '2026-03-10T01:00:00Z', price: 106 }],
		main_indicators: [
			{
				name: 'EMA Fast',
				color: '#22d3ee',
				data: [
					{ timestamp: '2026-03-10T00:00:00Z', value: 100.5 },
					{ timestamp: '2026-03-10T01:00:00Z', value: 102.5 },
				],
			},
		],
		sub_indicators: [
			{
				name: 'MACD',
				color: '#f59e0b',
				data: [
					{ timestamp: '2026-03-10T00:00:00Z', value: 0.2 },
					{ timestamp: '2026-03-10T01:00:00Z', value: 0.6 },
				],
			},
		],
		strategy_name: 'BTC-MACD-S0001',
		strategy_meta: 'BTC/USDT / 1h',
		strategy_params: {
			fast: 12,
			slow: 26,
			signal: 9,
		},
		warnings: [],
		...overrides,
	};
}

function deferred<T>(): {
	promise: Promise<T>;
	resolve: (value: T) => void;
	reject: (reason?: unknown) => void;
} {
	let resolve!: (value: T) => void;
	let reject!: (reason?: unknown) => void;
	const promise = new Promise<T>((resolvePromise, rejectPromise) => {
		resolve = resolvePromise;
		reject = rejectPromise;
	});
	return { promise, resolve, reject };
}

async function flush(): Promise<void> {
	await Promise.resolve();
	await tick();
	await Promise.resolve();
	await tick();
}

async function waitForCondition(
	predicate: () => boolean,
	options: { attempts?: number } = {},
): Promise<void> {
	const attempts = options.attempts ?? 18;
	for (let index = 0; index < attempts; index += 1) {
		if (predicate()) {
			return;
		}
		await flush();
	}
	throw new Error('Timed out waiting for expected UI state.');
}

function click(element: Element | null): void {
	expect(element).not.toBeNull();
	element?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
}

function setInputValue(element: HTMLInputElement | null, value: string): void {
	expect(element).not.toBeNull();
	if (!element) return;
	element.value = value;
	element.dispatchEvent(new Event('input', { bubbles: true }));
}

function setSelectValue(element: HTMLSelectElement | null, value: string): void {
	expect(element).not.toBeNull();
	if (!element) return;
	element.value = value;
	element.dispatchEvent(new Event('change', { bubbles: true }));
}

function clickButtonByText(target: HTMLDivElement, label: string): void {
	const buttons = Array.from(target.querySelectorAll('button'));
	const button = buttons.find((candidate) => (candidate.textContent ?? '').includes(label)) ?? null;
	click(button);
}

function clickByTestId(target: HTMLDivElement, testId: string): void {
	click(target.querySelector(`[data-testid="${testId}"]`));
}

async function openBacktestHistory(target: HTMLDivElement): Promise<void> {
	await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-runs"]') !== null);
	clickByTestId(target, 'strategy-tab-runs');
	await waitForCondition(() => target.querySelector('[data-testid^="backtest-row-"]') !== null);
}

async function openOptimizationTab(target: HTMLDivElement): Promise<void> {
	await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-parameters"]') !== null);
	clickByTestId(target, 'strategy-tab-parameters');
	await waitForCondition(() => target.textContent?.includes('Run Optimization') ?? false);
}

async function openRobustnessTab(target: HTMLDivElement): Promise<void> {
	await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-robustness"]') !== null);
	clickByTestId(target, 'strategy-tab-robustness');
	await waitForCondition(() => target.querySelector('#rb-run > summary') !== null);
	const summary = target.querySelector<HTMLElement>('#rb-run > summary')!;
	summary.click();
	expect(target.querySelector<HTMLDetailsElement>('#rb-run')?.open).toBe(true);
	await vi.waitFor(() => expect(target.textContent).toContain('Robustness Runners'), { timeout: 5000 });
}

async function openOptimizationHistory(target: HTMLDivElement): Promise<void> {
	await openOptimizationTab(target);
	await waitForCondition(() => target.querySelector('[data-testid^="optimization-row-"]') !== null);
}

async function openGauntletParamsPanel(target: HTMLDivElement): Promise<void> {
	await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-parameters"]') !== null);
	clickByTestId(target, 'strategy-tab-parameters');
	await waitForCondition(() => target.textContent?.includes('Gauntlet Parameters') ?? false);
}

async function waitForAddParamMetadata(target: HTMLDivElement): Promise<void> {
	await waitForCondition(() => {
		const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
		return addParamSelect !== null && addParamSelect.disabled === false;
	});
}

describe('/lab/strategy/[id] backtest history', () => {
	let target: HTMLDivElement;
	let app: MountedComponent | null = null;

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
		appMocks.pageValue = {
			params: { id: 'S0001' },
			url: new URL('http://localhost/lab/strategy/S0001'),
		};
		apiMocks.deleteResult.mockReset();
		apiMocks.getDatasets.mockReset();
		apiMocks.getJob.mockReset();
		apiMocks.getPipelineSettings.mockReset();
		apiMocks.getResult.mockReset();
		apiMocks.getResultChartContext.mockReset();
		apiMocks.getPrebuiltStrategies.mockReset();
		apiMocks.getStrategyContainer.mockReset();
		apiMocks.submitBacktest.mockReset();
		apiMocks.submitOptimization.mockReset();
		apiMocks.getDatasets.mockResolvedValue([]);
		apiMocks.getPipelineSettings.mockResolvedValue(pipelineSettings);
		backtestingMocks.runCostStressRobustness.mockReset();
		backtestingMocks.runMonteCarloRobustness.mockReset();
		backtestingMocks.runParamJitterRobustness.mockReset();
		backtestingMocks.runRegimeSplitRobustness.mockReset();
		backtestingMocks.runWalkForwardRobustness.mockReset();
		backtestingMocks.getRobustnessResult.mockReset();
		backtestingMocks.getHoldoutSummary.mockReset();
		backtestingMocks.getHoldoutSummary.mockResolvedValue(null);
		backtestingMocks.getStrategyOpenPosition.mockReset();
		backtestingMocks.submitWalkForwardRobustness.mockReset();
		backtestingMocks.updateStrategyDefaultParams.mockReset();
		backtestingMocks.getStrategyOpenPosition.mockResolvedValue({
			has_open_position: false,
			count: 0,
			positions: [],
		});
		lifecycleMocks.getGauntletStatus.mockReset();
		lifecycleMocks.explainStrategy.mockReset();
		lifecycleMocks.explainStrategy.mockResolvedValue({ strategy: null });
		lifecycleMocks.getPaperLiveReadiness.mockReset();
		lifecycleMocks.getPipelineConfig.mockReset();
		lifecycleMocks.getPromotionReadiness.mockReset();
		lifecycleMocks.getStrategyExecutionGrowth.mockReset();
		lifecycleMocks.runTimeframeSweep.mockReset();
		lifecycleMocks.getGauntletStatus.mockResolvedValue(gauntletStatus);
		lifecycleMocks.getPipelineConfig.mockResolvedValue(pipelineThresholds);
		lifecycleMocks.getPromotionReadiness.mockResolvedValue({
			ready: false,
			strategy_id: 'S0001',
			steps: [],
		});
		lifecycleMocks.getPaperLiveReadiness.mockResolvedValue({
			ready: false,
			strategy_id: 'S0001',
			steps: [],
		});
		lifecycleMocks.runTimeframeSweep.mockResolvedValue({
			ok: true,
			strategy_id: 'S0001',
			submitted: [],
			skipped: [],
			total_timeframes: 0,
		});
		toastMocks.addToast.mockReset();
		toastMocks.trackProcess.mockReset();
		toastMocks.trackedProcesses.set([]);
		window.confirm = vi.fn(() => true);
	});

	afterEach(() => {
		if (app) {
			unmount(app);
			app = null;
		}
		target.remove();
		vi.clearAllMocks();
	});

	it('shows the active workflow and feed repair without a competing promotion action', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		lifecycleMocks.explainStrategy.mockResolvedValue({ ok: true, strategy: {
			id: 'S0001', stage: 'gauntlet', status: 'waiting_evidence', promotable: false,
			gate_reason: 'Waiting for open interest history', next_action: { key: 'fix_data', label: 'Collect missing history' },
			blockers: [{ reason: 'Missing history', validation_steps: ['walk_forward'] }],
			evidence: { data_readiness: { verdict: 'needs_data', summary: 'Restore a missing stream', requirements: [
				{ key: 'stream:oi', stream: 'oi', status: 'missing', fix: { label: 'Download open interest' } },
			] } },
			comparisons: [{ label: 'Trades', current: 15, threshold: 20, unit: 'trades', direction: 'gte', passed: false }],
		} });
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-gate-outcome"]') !== null);
		const gate = target.querySelector('[data-testid="strategy-gate-outcome"]');
		expect(gate?.textContent).toContain('Download open interest');
		expect(gate?.textContent).toContain('walk forward');
		expect(gate?.textContent).toContain('≥ 20 trades');
		expect(gate?.querySelector('a[href="/data"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="overview-promote-button"]')).toBeNull();
	});

	it('holds promotion advice when a response belongs to another strategy', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		lifecycleMocks.explainStrategy.mockResolvedValue({ ok: true, strategy: {
			id: 'S0002', stage: 'gauntlet', status: 'ready', promotable: true, next_transition: { to_stage: 'paper' },
		} });
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="gate-evidence-unavailable"]') !== null);
		expect(target.querySelector('[data-testid="overview-promote-button"]')).toBeNull();
		expect(target.querySelector('[data-testid="gate-evidence-unavailable"]')?.textContent).toContain('Retry');
	});

	it('keeps experimental and held-back runs editable without offering to pin them', async () => {
		const payload = buildContainer([]);
		(payload.history as Record<string, unknown>).backtests = [
			buildHistoryItem('WHATIF', { config: { what_if: true } }),
			buildHistoryItem('HELD', { result_type: 'holdout' }),
			buildHistoryItem('FAILED', { metrics: { error: 'missing candles' } }),
			buildHistoryItem('REGULAR'),
		];
		apiMocks.getStrategyContainer.mockResolvedValue(payload);
		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);
		for (const id of ['WHATIF', 'HELD', 'FAILED']) {
			expect(target.querySelector(`[data-testid="set-default-backtest-params-${id}"]`)).toBeNull();
		}
		expect(target.querySelector('[data-testid="set-default-backtest-params-REGULAR"]')).not.toBeNull();
		clickByTestId(target, 'edit-backtest-params-WHATIF');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-param-editor-WHATIF"]') !== null);
		expect(backtestingMocks.updateStrategyDefaultParams).not.toHaveBeenCalled();
	});

	it('opens a linked report read-only while keeping the pinned baseline and return filters', async () => {
		appMocks.pageValue.url.searchParams.set('resultId', 'OLDER');
		appMocks.pageValue.url.searchParams.set('returnTo', '/lab?tab=history&page=2#results');
		const payload = buildContainer(['PINNED', 'OLDER']);
		(payload.strategy as Record<string, unknown>).pinned_backtest_id = 'PINNED';
		apiMocks.getStrategyContainer.mockResolvedValue(payload);
		apiMocks.getResult.mockImplementation(async (id: string) => buildResult(id, { strategy_id: 'S0001' }));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="performance-growth"]') !== null);
		expect(target.querySelector('[data-testid="run-facts-id"]')?.textContent).toBe('OLDER');
		expect(target.querySelector('[data-testid="performance-growth"] h2')?.textContent).toBe('Equity curve');
		expect(target.textContent).toContain('driven by run PINNED');
		expect(apiMocks.getResultChartContext).not.toHaveBeenCalled();
		expect(backtestingMocks.updateStrategyDefaultParams).not.toHaveBeenCalled();
		target.querySelector<HTMLButtonElement>('[data-testid="strategy-back"]')?.click();
		expect(appMocks.goto).toHaveBeenCalledWith('/lab?tab=history&page=2#results');
	});

	it('uses the resolved owner for the saved report and every request after startup renumbering', async () => {
		appMocks.pageValue = {
			params: { id: 'adl' },
			url: new URL('http://localhost/lab/strategy/adl?resultId=adl-manual-saved'),
		};
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		apiMocks.getResult.mockResolvedValue(buildResult('adl-manual-saved', {
			strategy_id: 'S0001', result_type: 'example', config: { strategy_id: 'adl', offline_example: true },
		}));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="offline-example"]') !== null);
		expect(apiMocks.getStrategyContainer).toHaveBeenCalledTimes(1);
		expect(apiMocks.getStrategyContainer).toHaveBeenCalledWith('adl', expect.objectContaining({ result_id: 'adl-manual-saved' }));
		expect(apiMocks.getResult).toHaveBeenCalledOnce();
		expect(lifecycleMocks.explainStrategy).toHaveBeenCalledWith('S0001');
		expect(lifecycleMocks.getStrategyExecutionGrowth).toHaveBeenCalledWith('S0001');
		expect(lifecycleMocks.getStrategyExecutionGrowth).not.toHaveBeenCalledWith('adl');
		expect(target.querySelector('[data-testid="run-facts-id"]')?.textContent).toBe('adl-manual-saved');
		expect(target.querySelector('[data-testid="offline-example"] a')?.getAttribute('href')).toBe('/backtest/new?strategy=adl');
		expect(target.querySelector('#runs-new-backtest')?.closest('details')?.open).toBe(false);
		expect(target.querySelector('[data-testid="report-oos"]')?.textContent).toContain('Out of sample');
	});

	it('reads a saved offline example outside canonical history without offering it as a baseline', async () => {
		appMocks.pageValue.url.searchParams.set('resultId', 'EXAMPLE');
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		apiMocks.getResult.mockResolvedValue(buildResult('EXAMPLE', {
			result_type: 'example', lifecycle_strategy_id: 'S0001', config: {
				offline_example: true,
				execution_contract: { fee_bps: 4.5, slippage_bps: 2, initial_capital: 12000, leverage: 1, execution_controls: null },
			},
		}));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="performance-growth"]') !== null);
		expect(target.querySelector('[data-testid="run-facts-id"]')?.textContent).toBe('EXAMPLE');
		expect(target.querySelector('[data-testid="offline-example"]')?.textContent).toContain('Offline example');
		expect(target.querySelector('[data-testid="backtest-row-EXAMPLE"]')).toBeNull();
		expect(target.querySelector('[data-testid="run-facts-costs"]')?.textContent).toContain('4.5 / 2 bps');
		expect(target.querySelector('[data-testid="performance-growth"] h2')?.textContent).toBe('Growth of $12,000');
		expect(target.textContent).not.toContain('No Gauntlet runs');
		expect(target.textContent).not.toContain('0 runs');
		expect(target.textContent).not.toContain('— sizing');
		expect(backtestingMocks.updateStrategyDefaultParams).not.toHaveBeenCalled();
	});

	it.each([
		['foreign owner', { strategy_id: 'S9999', lifecycle_strategy_id: 'S0001' }],
		['unknown owner', {}],
		['mismatched result', { id: 'ANOTHER', strategy_id: 'S0001' }],
		['unrelated artifact', { strategy_id: 'S0001', result_type: 'optimization' }],
	])('does not show a linked report with %s', async (_label, overrides) => {
		appMocks.pageValue.url.searchParams.set('resultId', 'WRONG');
		appMocks.pageValue.url.searchParams.set('returnTo', '//outside.invalid/landing');
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		apiMocks.getResult.mockResolvedValue(buildResult('WRONG', overrides));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="report-load-error"]') !== null);
		expect(target.querySelector('[data-testid="performance-growth"]')).toBeNull();
		expect(target.querySelector('[data-testid="report-retry"]')).not.toBeNull();
		target.querySelector<HTMLButtonElement>('[data-testid="strategy-back"]')?.click();
		expect(appMocks.goto).toHaveBeenCalledWith('/lab');
	});

	it('rejects result path traversal before any lookup', async () => {
		appMocks.pageValue.url.searchParams.set('resultId', '../other');
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer([]));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="report-load-error"]') !== null);
		expect(apiMocks.getResult).not.toHaveBeenCalled();
	});

	it('loads chart context when a backtest row is selected', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-chart"]') !== null);

		expect(apiMocks.getResult).toHaveBeenCalledWith('B1001');
		expect(apiMocks.getResultChartContext).toHaveBeenCalledWith('B1001');
		expect(target.querySelector('[data-testid="selected-chart-source"]')?.textContent).toContain('Stored snapshot');
		expect(target.querySelector('[data-testid="selected-chart-bar-count"]')?.textContent).toContain('2 bars');
		expect(target.querySelector('[data-testid="selected-chart-view-mode"]')?.textContent).toContain('Full history');
		expect(target.textContent).toContain('BTC-MACD-S0001');
	});

	// Two runs with DISTINCT symbol/timeframe/window: B1001 (BTC/1h, drives the form on
	// load) and B2002 (ETH/4h, a different span). Shared by the sync + reset tests.
	function buildTwoRunContainer(): Record<string, unknown> {
		const container = buildContainer(['B1001']);
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', {
				symbol: 'BTC/USDT',
				timeframe: '1h',
				start_date: '2025-03-11T00:00:00Z',
				end_date: '2026-03-11T00:00:00Z',
				config: { start: '2025-03-11T00:00:00Z', end: '2026-03-11T00:00:00Z', params: { fast: 12, slow: 26, signal: 9 } },
			}),
			buildHistoryItem('B2002', {
				symbol: 'ETH/USDT',
				timeframe: '4h',
				start_date: '2024-01-15T00:00:00Z',
				end_date: '2024-07-15T00:00:00Z',
				config: { start: '2024-01-15T00:00:00Z', end: '2024-07-15T00:00:00Z', params: { fast: 8, slow: 21, signal: 5 } },
			}),
		];
		return container;
	}

	it('puts the heatmap under Parameters and the market grid under Robustness, and the heatmap runs the Gauntlet request', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		// Every cell the same: settings the strategy never reads.
		apiMocks.strategyParamHeatmap.mockImplementation(async (request: { x: { values: number[] }; y: { values: number[] } }) => ({
			x: null, y: null, warnings: [],
			cells: request.x.values.flatMap((x) => request.y.values.map((y) => ({ x, y, trades: 12, oos_trades: 4, oos_return: 0.03, in_return: 0.01 }))),
		}));

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-robustness"]') !== null);
		// Both sweeps answer "does it generalize", so they live with the robustness tests.
		expect(target.querySelector('[data-testid="strategy-tab-heatmap"]')).toBeNull();
		expect(target.querySelector('[data-testid="strategy-tab-markets"]')).toBeNull();

		clickByTestId(target, 'strategy-tab-robustness');
		await waitForCondition(() => target.querySelector('[data-testid="strategy-markets-tab"]') !== null);
		// The market grid sits beside Breadth: both ask whether the edge travels to other coins.
		expect(target.querySelector('#rb-other-coins [data-testid="strategy-markets-tab"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="strategy-heatmap-tab"]')).toBeNull();
		// The heatmap is a sensitivity check on the settings, so it lives with them.
		clickByTestId(target, 'strategy-tab-parameters');
		await waitForCondition(() => target.querySelector('[data-testid="strategy-heatmap-tab"]') !== null);
		clickButtonByText(target, 'Run heatmap');
		await waitForCondition(() => apiMocks.strategyParamHeatmap.mock.calls.length > 0);
		const [request, signal] = apiMocks.strategyParamHeatmap.mock.calls[0];
		expect(request).toMatchObject({
			strategy_id: 'S0001',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			params: { fast: 12, slow: 26, signal: 9 },
			x: { target: 'param', name: 'fast' },
			y: { target: 'param', name: 'slow' },
		});
		expect(signal).toBeInstanceOf(AbortSignal);
		await waitForCondition(() => target.querySelector('[data-testid="heatmap-verdict"]') !== null);
		const verdict = target.querySelector('[data-testid="heatmap-verdict"]')?.textContent ?? '';
		expect(verdict).toContain('no effect');
		expect(verdict).toContain('every value of fast and slow gave identical trades and returns');

		clickByTestId(target, 'strategy-tab-summary');
		await waitForCondition(() => target.querySelector('[data-testid="strategy-heatmap-tab"]') === null);
		expect(target.querySelector('[data-testid="strategy-markets-tab"]')).toBeNull();
	});

	it('syncs the backtest symbol, timeframe and window to the run when a gauntlet history row is clicked', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildTwoRunContainer());
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const symbolInput = () => target.querySelector('#container-backtest-symbol') as HTMLInputElement | null;
		const timeframeInput = () => target.querySelector('#container-backtest-timeframe') as HTMLSelectElement | null;
		const startInput = () => target.querySelector('#container-backtest-start') as HTMLInputElement | null;
		const endInput = () => target.querySelector('#container-backtest-end') as HTMLInputElement | null;
		// On load the form takes the container default (FIRST run's) context.
		expect(symbolInput()?.value).toBe('BTC/USDT');
		expect(timeframeInput()?.value).toBe('1h');
		expect(startInput()?.value).toBe('2025-03-11');
		expect(endInput()?.value).toBe('2026-03-11');

		// Clicking the second row re-points symbol/timeframe/window at THAT run.
		clickByTestId(target, 'backtest-row-B2002');
		await waitForCondition(() => startInput()?.value === '2024-01-15');
		expect(symbolInput()?.value).toBe('ETH/USDT');
		expect(timeframeInput()?.value).toBe('4h');
		expect(startInput()?.value).toBe('2024-01-15');
		expect(endInput()?.value).toBe('2024-07-15');
	});

	it('restores the container default symbol/timeframe/window when Reset to Defaults is clicked after selecting a run', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildTwoRunContainer());
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const symbolInput = () => target.querySelector('#container-backtest-symbol') as HTMLInputElement | null;
		const timeframeInput = () => target.querySelector('#container-backtest-timeframe') as HTMLSelectElement | null;
		const startInput = () => target.querySelector('#container-backtest-start') as HTMLInputElement | null;
		const endInput = () => target.querySelector('#container-backtest-end') as HTMLInputElement | null;

		// Move the full context to the second run, then Reset to Defaults must restore the
		// container default (first run) symbol/timeframe/window — not leave it on the run.
		clickByTestId(target, 'backtest-row-B2002');
		await waitForCondition(() => startInput()?.value === '2024-01-15');

		// The draft editor lives on Parameters; its reset also restores the backtest market and window.
		await openGauntletParamsPanel(target);
		clickByTestId(target, 'backtest-params-reset');
		clickByTestId(target, 'strategy-tab-runs');
		await waitForCondition(() => startInput()?.value === '2025-03-11');
		expect(symbolInput()?.value).toBe('BTC/USDT');
		expect(timeframeInput()?.value).toBe('1h');
		expect(startInput()?.value).toBe('2025-03-11');
		expect(endInput()?.value).toBe('2026-03-11');
	});

	it('opens TradingView Pine in a copyable script panel', async () => {
		const writeText = vi.fn().mockResolvedValue(undefined);
		Object.defineProperty(navigator, 'clipboard', {
			value: { writeText },
			configurable: true,
		});
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));

		app = mount(StrategyDetailPage, { target });
		// TradingView sits in the header's More menu.
		await waitForCondition(() => target.querySelector('[data-testid="strategy-export-trigger"]') !== null);
		clickByTestId(target, 'strategy-export-trigger');
		await waitForCondition(() => target.querySelector('[data-testid="export-tradingview-button"]') !== null);

		clickByTestId(target, 'export-tradingview-button');
		await waitForCondition(() => target.querySelector('[data-testid="tradingview-export-dialog"]') !== null);

		const script = target.querySelector<HTMLTextAreaElement>('[data-testid="tradingview-export-script"]');
		expect(script?.value).toContain('//@version=6');
		expect(script?.value).toContain('fast_len = input.int(12, "MACD fast length"');
		expect(target.querySelector('[data-testid="tradingview-export-dialog"]')?.textContent).toContain('TradingView Pine Strategy');

		clickByTestId(target, 'copy-tradingview-script');
		await waitForCondition(() => writeText.mock.calls.length > 0);

		expect(writeText).toHaveBeenCalledWith(expect.stringContaining('strategy('));
		await waitForCondition(() => target.textContent?.includes('Copied') ?? false);
		expect(target.textContent).toContain('Copied');
	});

	it('shows result details while chart context is still loading', async () => {
		const chartRequest = deferred<Record<string, unknown>>();
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(() => chartRequest.promise);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-chart-loading"]') !== null);

		expect(target.textContent).toContain('Trade chart');
		expect(target.textContent).not.toContain('Loading result details...');
		expect(target.querySelector('[data-testid="selected-chart-loading-chip"]')).not.toBeNull();

		chartRequest.resolve(buildChartContext('B1001'));
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-chart"]') !== null);

		expect(target.querySelector('[data-testid="selected-chart-source"]')?.textContent).toContain('Stored snapshot');
	});

	it('normalizes ratio-based selected result metrics from live API payloads', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) =>
			buildResult(resultId, {
				metrics: {
					annualized_return_pct: 4.57535,
					total_return_pct: undefined,
					total_return: 1.27757,
					sharpe_ratio: 2.937,
					max_drawdown_pct: undefined,
					max_drawdown: 0.17368,
					win_rate: 0.3991,
					total_trades: 223,
					profit_factor: 1.507,
				},
			}),
		);
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-total-return"]') !== null);

		expect(target.querySelector('[data-testid="selected-result-cagr"]')?.textContent).toContain('457.54%');
		expect(target.querySelector('[data-testid="selected-result-total-return"]')?.textContent).toContain('127.76%');
		expect(target.querySelector('[data-testid="selected-result-max-drawdown"]')?.textContent).toContain('17.37%');
		expect(target.querySelector('[data-testid="selected-result-win-rate"]')?.textContent).toContain('39.91%');
	});

	it('preserves percent-point metrics for legacy history and selected results', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		expect(target.querySelector('[data-testid="backtest-row-B1001"]')?.textContent).not.toContain('522.00%');

		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-total-return"]') !== null);

		expect(target.querySelector('[data-testid="selected-result-cagr"]')?.textContent).toContain('7.59%');
		expect(target.querySelector('[data-testid="selected-result-total-return"]')?.textContent).toContain('5.22%');
		expect(target.querySelector('[data-testid="selected-result-max-drawdown"]')?.textContent).toContain('27.11%');
		expect(target.querySelector('[data-testid="selected-result-win-rate"]')?.textContent).toContain('48.60%');
	});

	it('shows failed optimization rows as failed instead of fake zero-result runs', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				optimizations: [
					buildHistoryItem('OPT1001', {
						result_type: 'optimization',
						metrics: {},
						config: {
							status: 'failed',
							error: 'Grid search timed out after 300s',
							n_trials: 100,
							start: '2022-03-14T00:00:00Z',
							end: '2026-03-13T00:00:00Z',
						},
					}),
				],
			}),
		);
		apiMocks.getResult.mockResolvedValue(
			buildResult('OPT1001', {
				result_type: 'optimization',
				status: 'failed',
				error: 'Grid search timed out after 300s',
				metrics: {
					status: 'failed',
					error: 'Grid search timed out after 300s',
				},
				config: {
					status: 'failed',
					error: 'Grid search timed out after 300s',
					n_trials: 100,
					start: '2022-03-14T00:00:00Z',
					end: '2026-03-13T00:00:00Z',
				},
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationHistory(target);

		const row = target.querySelector('[data-testid="optimization-row-OPT1001"]');
		expect(row?.textContent).toContain('Failed');
		expect(row?.textContent).toContain('Grid search timed out after 300s');
		expect(row?.textContent).toContain('100');
		expect(row?.textContent).not.toContain('0.00%');

		clickByTestId(target, 'optimization-row-OPT1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-status-banner"]') !== null);

		expect(apiMocks.getResultChartContext).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="selected-result-status-badge"]')?.textContent).toContain('Failed');
		expect(target.querySelector('[data-testid="selected-result-status-banner"]')?.textContent).toContain('failed');
		expect(target.querySelector('[data-testid="selected-result-error-detail"]')?.textContent).toContain('Grid search timed out after 300s');
		expect(target.querySelector('[data-testid="selected-result-total-return"]')).toBeNull();
		expect(target.textContent).not.toContain('Loading result details...');
	});

	it('shows numeric optimization parameter controls (including zero-valued) and skips non-numeric params', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				params: {
					fast: 12,
					slow: 26.5,
					signal: 9,
					enabled: true,
					mode: 'trend',
					meta: { source: 'rule' },
					zero: 0,
					leverage: 0,
				},
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		expect(target.querySelector('[data-testid="optimization-params-panel"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-fast"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-slow"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-signal"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-enabled"]')).toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-mode"]')).toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-meta"]')).toBeNull();
		expect(target.querySelector('[data-testid="opt-param-select-leverage"]')).toBeNull();
		expect(target.querySelector('[data-testid="opt-exec-select-leverage"]')).not.toBeNull();
		// A numeric param defaulting to exactly 0 (e.g. an off-by-default threshold) is now
		// optimizable — its range is seeded via the step fallback rather than being hidden.
		expect(target.querySelector('[data-testid="opt-param-select-zero"]')).not.toBeNull();
	});

	it('selects and clears every optimization parameter via the select-all checkbox', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], { params: { fast: 12, slow: 26, signal: 9 } }),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		const panel = () => target.querySelector('[data-testid="optimization-params-panel"]') as HTMLElement | null;
		const selectAll = () => target.querySelector('[data-testid="opt-param-select-all"]') as HTMLInputElement | null;
		const paramBox = (key: string) =>
			target.querySelector(`[data-testid="opt-param-select-${key}"]`) as HTMLInputElement | null;

		// Nothing selected on load.
		expect(selectAll()).not.toBeNull();
		expect(selectAll()?.checked).toBe(false);
		expect(selectAll()?.indeterminate).toBe(false);
		expect(panel()?.textContent).toContain('0 selected');

		// Select all -> every param checkbox checked, header count reflects it.
		clickByTestId(target, 'opt-param-select-all');
		await waitForCondition(() => panel()?.textContent?.includes('3 selected') ?? false);
		expect(paramBox('fast')?.checked).toBe(true);
		expect(paramBox('slow')?.checked).toBe(true);
		expect(paramBox('signal')?.checked).toBe(true);
		expect(selectAll()?.checked).toBe(true);
		expect(selectAll()?.indeterminate).toBe(false);

		// Toggle select-all off -> everything cleared (clean toggle: it was fully checked).
		clickByTestId(target, 'opt-param-select-all');
		await waitForCondition(() => panel()?.textContent?.includes('0 selected') ?? false);
		expect(paramBox('fast')?.checked).toBe(false);
		expect(paramBox('slow')?.checked).toBe(false);
		expect(paramBox('signal')?.checked).toBe(false);
		expect(selectAll()?.checked).toBe(false);
		expect(selectAll()?.indeterminate).toBe(false);

		// Selecting a single param puts select-all into the indeterminate (some, not all) state.
		clickByTestId(target, 'opt-param-select-signal');
		await waitForCondition(() => selectAll()?.indeterminate === true);
		expect(selectAll()?.checked).toBe(false);
		expect(panel()?.textContent).toContain('1 selected');
	});

	it('submits selected optimization parameter ranges', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				params: {
					fast: 12,
					slow: 26,
					signal: 9,
					execution_profile: {
						initial_capital: 10000,
						fee_bps: 10,
						slippage_bps: 5,
						leverage: 2,
						sizing_mode: 'fraction',
						risk_per_trade: 0.01,
						stop_loss_pct: 2,
					},
				},
			}),
		);
		apiMocks.submitOptimization.mockResolvedValue({ job_id: 'OPT-JOB-1', status: 'succeeded' });

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		setSelectValue(target.querySelector<HTMLSelectElement>('#container-opt-timeframe'), '4h');
		setInputValue(target.querySelector<HTMLInputElement>('#container-opt-start'), '2025-01-15');
		setInputValue(target.querySelector<HTMLInputElement>('#container-opt-end'), '2025-03-15');
		setSelectValue(target.querySelector<HTMLSelectElement>('#container-opt-objective'), 'total_return_pct');
		setInputValue(target.querySelector<HTMLInputElement>('#container-opt-trials'), '25');

		clickByTestId(target, 'opt-param-select-fast');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-min-fast"]'), '10');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-max-fast"]'), '20');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-step-fast"]'), '2');
		clickByTestId(target, 'opt-param-select-signal');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-min-signal"]'), '5');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-max-signal"]'), '11');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-step-signal"]'), '1');
		await waitForCondition(() => target.querySelector('[data-testid="opt-exec-select-leverage"]') !== null);
		clickByTestId(target, 'opt-exec-select-leverage');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-min-leverage"]'), '1');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-max-leverage"]'), '3');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-step-leverage"]'), '1');
		clickByTestId(target, 'opt-exec-select-stop_loss_pct');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-min-stop_loss_pct"]'), '1');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-max-stop_loss_pct"]'), '4');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-step-stop_loss_pct"]'), '1');
		await flush();

		clickButtonByText(target, 'Run Optimization');
		await waitForCondition(() => apiMocks.submitOptimization.mock.calls.length > 0);

		expect(apiMocks.submitOptimization).toHaveBeenCalledWith(expect.objectContaining({
			strategy_id: 'S0001',
			strategy_name: 'BTC-MACD-S0001',
			symbol: 'BTC/USDT',
			timeframe: '4h',
			start: '2025-01-15T00:00:00.000Z',
			end: '2025-03-15T00:00:00.000Z',
			objective: 'total_return_pct',
			n_trials: 25,
			parameter_ranges: {
				fast: { min: 10, max: 20, step: 2 },
				signal: { min: 5, max: 11, step: 1 },
			},
			execution_parameter_ranges: {
				leverage: { min: 1, max: 3, step: 1 },
				stop_loss_pct: { min: 1, max: 4, step: 1 },
			},
			execution_profile: expect.objectContaining({
				initial_capital: 10000,
				fee_bps: 10,
				slippage_bps: 5,
				leverage: 2,
				sizing_mode: 'fraction',
				risk_per_trade: 0.01,
				stop_loss_pct: 2,
			}),
			leverage: 2,
			stop_loss_pct: 2,
		}));
	});

	it('normalizes legacy zero leverage params before optimization submit', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				params: {
					fast: 12,
					slow: 26,
					signal: 9,
					leverage: 0,
				},
			}),
		);
		apiMocks.submitOptimization.mockResolvedValue({ job_id: 'OPT-JOB-LEGACY-LEV', status: 'succeeded' });

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		clickByTestId(target, 'opt-param-select-fast');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-min-fast"]'), '10');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-max-fast"]'), '20');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-step-fast"]'), '2');
		await flush();

		clickButtonByText(target, 'Run Optimization');
		await waitForCondition(() => apiMocks.submitOptimization.mock.calls.length > 0);

		const payload = apiMocks.submitOptimization.mock.calls[0][0];
		expect(payload).toEqual(expect.objectContaining({
			strategy_id: 'S0001',
			leverage: 1,
			parameter_ranges: {
				fast: { min: 10, max: 20, step: 2 },
			},
			execution_profile: expect.objectContaining({
				leverage: 1,
			}),
		}));
		expect(payload.parameter_ranges).not.toHaveProperty('leverage');
		expect(target.textContent).not.toContain('Leverage must be greater than 0 and no more than 125.');
	});

	it('blocks invalid execution leverage ranges before optimization submit', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				params: {
					fast: 12,
					slow: 26,
					signal: 9,
				},
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		await waitForCondition(() => target.querySelector('[data-testid="opt-exec-select-leverage"]') !== null);
		clickByTestId(target, 'opt-exec-select-leverage');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-min-leverage"]'), '0');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-max-leverage"]'), '2');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-exec-step-leverage"]'), '1');
		await flush();

		clickButtonByText(target, 'Run Optimization');
		await flush();

		expect(apiMocks.submitOptimization).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="opt-exec-error-leverage"]')?.textContent).toContain('leverage minimum must be greater than zero.');
	});

	it('blocks optimization submit when a selected range is invalid', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				params: {
					fast: 12,
					slow: 26,
					signal: 9,
				},
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationTab(target);

		clickByTestId(target, 'opt-param-select-fast');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-min-fast"]'), '20');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-max-fast"]'), '10');
		setInputValue(target.querySelector<HTMLInputElement>('[data-testid="opt-param-step-fast"]'), '0');
		await flush();

		clickButtonByText(target, 'Run Optimization');
		await flush();

		expect(apiMocks.submitOptimization).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="opt-param-error-fast"]')?.textContent).toContain('Minimum must be on or before maximum.');
		expect(target.textContent).toContain('Minimum must be on or before maximum.');
	});

	it('auto-selects the newest backtest after a successful run', async () => {
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B2002', 'B1001']));
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-1', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.getResultChartContext.mock.calls.some((call) => call[0] === 'B2002'));
		await waitForCondition(() => target.querySelector('[data-testid="selected-chart-source"]') !== null);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			strategy_id: 'S0001',
			strategy_name: 'BTC-MACD-S0001',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			preserve_result: true,
			params: {
				fast: 12,
				slow: 26,
				signal: 9,
			},
		}), { background: true });
		expect(target.textContent).toContain('B2002');
		expect(target.querySelector('[data-testid="selected-chart-source"]')?.textContent).toContain('Stored snapshot');
	});

	it('opens the completed job’s exact report even when it was a what-if run', async () => {
		const updated = buildContainer(['B3003', 'B2002', 'B1001']);
		const history = updated.history as { backtests: Record<string, unknown>[] };
		history.backtests[1] = buildHistoryItem('B2002', { config: { what_if: true } });
		apiMocks.getStrategyContainer.mockResolvedValueOnce(buildContainer(['B1001'])).mockResolvedValueOnce(updated);
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-2', status: 'queued', result_id: 'B2002' });
		apiMocks.getJob.mockResolvedValue({ status: 'succeeded', result_id: 'B2002' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));
		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.getResultChartContext.mock.calls.some(([id]) => id === 'B2002'));
		expect(apiMocks.getResultChartContext).not.toHaveBeenCalledWith('B3003');
	});

	it('keeps edits made while a background Gauntlet run is finishing', async () => {
		const job = deferred<{ status: string; result_id: string }>();
		apiMocks.getStrategyContainer.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B2002', 'B1001']));
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-2', status: 'queued', result_id: 'B2002' });
		apiMocks.getJob.mockReturnValue(job.promise);
		apiMocks.getResult.mockImplementation(async (id: string) => buildResult(id));
		apiMocks.getResultChartContext.mockImplementation(async (id: string) => buildChartContext(id));
		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.getJob.mock.calls.length === 1);
		const symbol = () => target.querySelector<HTMLInputElement>('#container-backtest-symbol')!;
		symbol().value = 'ETH/USDT';
		symbol().dispatchEvent(new Event('input', { bubbles: true }));
		await flush();
		expect(symbol().value).toBe('ETH/USDT');
		job.resolve({ status: 'succeeded', result_id: 'B2002' });
		await waitForCondition(() => apiMocks.getResultChartContext.mock.calls.some(([id]) => id === 'B2002'));
		expect(symbol().value).toBe('ETH/USDT');
	});

	it.each(['submission', 'poll'])('keeps an old strategy’s pending %s out of a new strategy', async (pending) => {
		const response = deferred<{ job_id: string; status: string }>();
		const job = deferred<{ status: string }>();
		const next = buildContainer(['B2002'], { strategyName: 'Next strategy' });
		Object.assign(next.strategy as object, { id: 'S0002', display_id: 'S0002' });
		apiMocks.getStrategyContainer
			.mockImplementation(async (id) => id === 'S0001' ? buildContainer(['B1001']) : next);
		apiMocks.submitBacktest.mockReturnValue(response.promise);
		apiMocks.getJob.mockReturnValue(job.promise);
		apiMocks.getResult.mockImplementation(async (id: string) => buildResult(id));
		apiMocks.getResultChartContext.mockImplementation(async (id: string) => buildChartContext(id));
		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length === 1);
		if (pending === 'poll') {
			response.resolve({ job_id: 'JOB-OLD', status: 'queued' });
			await waitForCondition(() => apiMocks.getJob.mock.calls.length === 1);
		}

		const page = { params: { id: 'S0002' }, url: new URL('http://localhost/lab/strategy/S0002') };
		for (const callback of appMocks.subscribers) callback(page);
		await waitForCondition(() => target.querySelector('[data-testid="backtest-row-B2002"]') !== null);
		response.resolve({ job_id: 'JOB-OLD', status: 'succeeded' });
		job.resolve({ status: 'succeeded' });
		await flush();
		expect(target.textContent).not.toContain('JOB-OLD');
		expect(target.textContent).not.toContain('Gauntlet completed.');
		expect(toastMocks.addToast).not.toHaveBeenCalledWith('Gauntlet completed', 'success', '/lab/strategy/S0002');
		const button = [...target.querySelectorAll('button')].find((el) => el.textContent?.includes('Run the Gauntlet'));
		expect(button?.disabled).toBe(false);
	});

	it('surfaces stock datasets as backtestable symbol suggestions', async () => {
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B1001']));
		apiMocks.getDatasets.mockResolvedValue([
			{
				symbol: 'AAPL',
				timeframe: '1h',
				source: 'polygon',
				start_ts: '2025-03-11T00:00:00Z',
				end_ts: '2026-03-11T00:00:00Z',
				row_count: 4000,
				asset_class: 'stock',
				market_type: 'equity',
			},
		]);
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-STOCK-1', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		await waitForCondition(() => target.querySelector('#container-backtest-symbol-suggestions option[value="AAPL"]') !== null);
		expect(target.textContent).toContain('Local backtest universe includes stocks / ETFs');

		const symbolInput = target.querySelector<HTMLInputElement>('#container-backtest-symbol');
		setInputValue(symbolInput, 'AAPL');
		await flush();

		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			symbol: 'AAPL',
			timeframe: '1h',
		}), { background: true });
	});

	it('shows editable parameters on Parameters and backtests the edited draft', async () => {
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B1001']));
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-PARAMS-1', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openGauntletParamsPanel(target);

		expect(target.querySelector('[data-testid="backtest-parameter-panel"]')).not.toBeNull();
		expect(target.textContent).toContain('Gauntlet Parameters');

		const fastInput = Array.from(target.querySelectorAll<HTMLInputElement>('[data-testid="backtest-parameter-editor"] input[type="number"]'))
			.find((input) => input.value === '12') ?? null;
		setInputValue(fastInput, '15');
		await flush();

		// "Run backtest with these settings" carries the draft over to the Backtests form.
		clickByTestId(target, 'parameters-run-backtest');
		await waitForCondition(() => target.querySelector('#runs-new-backtest') !== null);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			strategy_id: 'S0001',
			params: {
				fast: 15,
				slow: 26,
				signal: 9,
			},
		}), { background: true });
	});

	it('expands compact backtest parameter summaries from the overflow chip', async () => {
		const params = {
			alpha: 1,
			beta: 2,
			delta: 4,
			epsilon: 5,
			gamma: 3,
			leverage: 2,
			theta: 7,
			zeta: 6,
		};
		const container = buildContainer([], { params });
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', {
				config: { params },
			}),
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const summary = target.querySelector('[data-testid="backtest-param-summary-B1001"]');
		expect(summary?.textContent).toContain('alpha=1');
		expect(summary?.textContent).toContain('+4 more');
		expect(summary?.textContent).not.toContain('gamma=3');

		clickByTestId(target, 'backtest-param-overflow-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-param-summary-B1001"]')?.textContent?.includes('gamma=3') ?? false);
		expect(target.querySelector('[data-testid="backtest-param-overflow-B1001"]')?.textContent).toContain('Show less');

		clickByTestId(target, 'backtest-param-overflow-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-param-summary-B1001"]')?.textContent?.includes('+4 more') ?? false);
		expect(target.querySelector('[data-testid="backtest-param-summary-B1001"]')?.textContent).not.toContain('gamma=3');
	});

	it('pins the active/default Gauntlet run to the top of the history list regardless of sort', async () => {
		// The pinned run is the OLDER one, so the default created-desc sort would push
		// it below the newer run. withPinnedFirst must hoist it back to the top.
		const newer = buildHistoryItem('B_NEW', { created_at: '2026-05-01T00:00:00Z' });
		const older = buildHistoryItem('B_OLD', { created_at: '2026-01-01T00:00:00Z' });
		const container = buildContainer([]);
		(container.history as Record<string, unknown>).backtests = [newer, older];
		(container.history as Record<string, unknown>).all = [newer, older];
		(container.strategy as Record<string, unknown>).pinned_backtest_id = 'B_OLD';
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const rows = Array.from(target.querySelectorAll('[data-testid^="backtest-row-"]'));
		expect(rows[0]?.getAttribute('data-testid')).toBe('backtest-row-B_OLD');
		// The active row carries the green inset border and an Active badge.
		expect(rows[0]?.getAttribute('class') ?? '').toContain('emerald');
		expect(rows[0]?.textContent).toContain('Active');
	});

	it('does not flag the active run\'s execution params as changed (no amber chips)', async () => {
		// The active/pinned run's stored params ARE the strategy default, so every chip —
		// including execution_profile and leverage that the alpha-param view strips —
		// must read as unchanged. A genuinely different value still highlights amber.
		const activeParams = {
			fast: 12,
			leverage: 2,
			execution_profile: { sizing_mode: 'fraction', risk_per_trade: 0.01 },
		};
		const container = buildContainer([], { params: activeParams });
		const active = buildHistoryItem('B_ACTIVE', { config: { params: activeParams } });
		const other = buildHistoryItem('B_OTHER', {
			config: { params: { fast: 12, leverage: 5 } },
		});
		(container.history as Record<string, unknown>).backtests = [active, other];
		(container.history as Record<string, unknown>).all = [active, other];
		(container.strategy as Record<string, unknown>).pinned_backtest_id = 'B_ACTIVE';
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const activeChips = Array.from(
			target.querySelectorAll('[data-testid="backtest-param-summary-B_ACTIVE"] span'),
		);
		const leverageChip = activeChips.find((chip) => chip.textContent?.includes('leverage=2'));
		const profileChip = activeChips.find((chip) => chip.textContent?.includes('execution_profile'));
		expect(leverageChip).toBeTruthy();
		expect(leverageChip?.getAttribute('class') ?? '').not.toContain('yellow');
		expect(profileChip?.getAttribute('class') ?? '').not.toContain('yellow');

		// A run whose leverage differs from the default still flags the changed highlight.
		const otherChips = Array.from(
			target.querySelectorAll('[data-testid="backtest-param-summary-B_OTHER"] span'),
		);
		const otherLeverage = otherChips.find((chip) => chip.textContent?.includes('leverage=5'));
		expect(otherLeverage?.getAttribute('class') ?? '').toContain('yellow');
	});

	it('marks the Gauntlet Parameters card active (green) when no backtest run is pinned', async () => {
		// No pinned run => the manually-saved container defaults are the active params,
		// so the Gauntlet Parameters card surfaces a green Active treatment.
		const container = buildContainer(['B1001']);
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openGauntletParamsPanel(target);

		const panel = target.querySelector('[data-testid="backtest-parameter-panel"]');
		expect(panel?.getAttribute('class') ?? '').toContain('emerald');
		expect(panel?.querySelector('summary')?.textContent).toContain('Active');
	});

	it('shows execution settings inside the Gauntlet Parameters panel', async () => {
		// The Gauntlet Parameters panel must render the shared execution-settings form
		// seeded from the saved execution_profile.
		const container = buildContainer(['B1001'], {
			params: {
				fast: 12,
				execution_profile: { sizing_mode: 'fraction', risk_per_trade: 0.02, leverage: 3 },
			},
		});
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openGauntletParamsPanel(target);
		await waitForCondition(() => target.textContent?.includes('Gauntlet Parameters') ?? false);
		await waitForCondition(() => target.textContent?.includes('Execution Settings') ?? false);

		expect(target.textContent).toContain('Sizing Mode');
		// Fraction sizing reveals the Risk Per Trade field.
		expect(target.textContent).toContain('Risk Per Trade');
		// The Sizing Mode select reflects the saved execution_profile.
		const sizingSelect = Array.from(target.querySelectorAll<HTMLSelectElement>('select')).find(
			(select) => Array.from(select.options).some((option) => option.value === 'fraction'),
		);
		expect(sizingSelect?.value).toBe('fraction');
	});

	it('does not show the params draft as permanently dirty when the strategy has a saved execution_profile', async () => {
		// Regression: execution_profile is persisted INSIDE params but must be
		// stripped from the alpha-param draft on BOTH sides (strategyParams and
		// paramsDraft). Otherwise a freshly-loaded strategy reads as permanently
		// "Unsaved"/"Draft has changes" (the Save button never disables).
		const container = buildContainer([], {
			params: { fast: 12, slow: 26, signal: 9, execution_profile: { sizing_mode: 'fraction', risk_per_trade: 0.02, stop_loss_pct: 2 } },
		});
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		// Open the Gauntlet section (no history rows needed) and reach the params pane
		// on its DEFAULT view — the exact state the user reported as stuck "Unsaved".
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-parameters"]') !== null);
		clickByTestId(target, 'strategy-tab-parameters');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-params-save"]') !== null);

		const save = target.querySelector('[data-testid="backtest-params-save"]') as HTMLButtonElement | null;
		expect(save).not.toBeNull();
		expect(save?.disabled).toBe(true); // a freshly-loaded saved profile is NOT dirty -> Save disabled
		expect(target.textContent).not.toContain('Draft has changes');
	});

	it('loads gauntlet execution settings from a selected history row and resets to defaults', async () => {
		const container = buildContainer([], {
			params: { fast: 12, slow: 26, signal: 9, leverage: 1 },
		});
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', {
				config: {
					params: { fast: 15, slow: 30, signal: 8, leverage: 2 },
					initial_capital: 25000,
					fee_bps: 8,
					slippage_bps: 4,
					leverage: 2,
					sizing_mode: 'fraction',
					risk_per_trade: 0.03,
					stop_loss_pct: 5,
					take_profit_pct: 11,
				},
			}),
		];
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(container)
			.mockResolvedValueOnce(container);
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-EXEC-1', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.textContent?.includes('Run B1001') ?? false);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			params: expect.objectContaining({ fast: 15, slow: 30, signal: 8 }),
			initial_capital: 25000,
			fee_bps: 8,
			slippage_bps: 4,
			leverage: 2,
			sizing_mode: 'fraction',
			risk_per_trade: 0.03,
			stop_loss_pct: 5,
			take_profit_pct: 11,
		}), { background: true });

		await waitForCondition(() => apiMocks.getStrategyContainer.mock.calls.length >= 2);
		await waitForCondition(() => target.textContent?.includes('Run B1001') ?? false);
		apiMocks.submitBacktest.mockClear();
		await openGauntletParamsPanel(target);
		clickByTestId(target, 'backtest-params-reset');
		await waitForCondition(() => target.textContent?.includes('Container defaults') ?? false);
		clickByTestId(target, 'strategy-tab-runs');
		await waitForCondition(() => target.querySelector('#runs-new-backtest') !== null);
		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			params: expect.objectContaining({ fast: 12, slow: 26, signal: 9 }),
			initial_capital: 10000,
			fee_bps: 4.5,
			slippage_bps: 2,
			leverage: 1,
			sizing_mode: 'full',
		}), { background: true });
	});

	describe('Add Param controls', () => {
		beforeEach(() => {
			apiMocks.getPrebuiltStrategies.mockResolvedValue(buildPrebuiltStrategies());
		});

		it('matches prebuilt param metadata by stable strategy type for generated container names', async () => {
			apiMocks.getPrebuiltStrategies.mockResolvedValue(
				buildPrebuiltStrategies(
					{
						ema_length: { type: 'number', default: 45, min: 1, max: 100, step: 1 },
						roc_length: { type: 'number', default: 10, min: 1, max: 30, step: 1 },
						rsi_exit: { type: 'number', default: 84, min: 1, max: 100, step: 1 },
						use_adx_filter: { type: 'boolean', default: true },
					},
					{
						name: 'ETH-RSI_MOMENTUM-S7762062',
						api_name: 'rsi_momentum',
						description: 'Prebuilt RSI momentum strategy',
					},
				),
			);
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					strategyName: 'BTC-RSI_MOMENTUM-S00329',
					configurationType: 'rsi_momentum',
					params: {
						ema_length: 45,
						roc_length: 10,
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.querySelector('[data-testid="add-param-select"]') !== null);
			await waitForCondition(() => target.textContent?.includes('available from ETH-RSI_MOMENTUM-S7762062.') ?? false);

			const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
			expect(addParamSelect?.disabled).toBe(false);
			const optionValues = Array.from(addParamSelect?.options ?? []).map((option) => option.value);
			expect(optionValues).toEqual(expect.arrayContaining(['rsi_exit', 'use_adx_filter']));
		});

		it('filters the Add Param dropdown to supported params that are not already in the draft', async () => {
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
						custom_note: 'keep this draft note',
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.querySelector('[data-testid="add-param-select"]') !== null);
			await waitForAddParamMetadata(target);

			const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
			expect(addParamSelect).not.toBeNull();
			expect(addParamSelect?.disabled).toBe(false);
			const optionValues = Array.from(addParamSelect?.options ?? []).map((option) => option.value);
			expect(optionValues).toEqual(expect.arrayContaining(['slow', 'signal', 'threshold']));
			expect(optionValues).not.toContain('fast');
		});

		it('adds a selected param to the draft with its default value', async () => {
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
						custom_note: 'keep this draft note',
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.querySelector('[data-testid="add-param-select"]') !== null);
			await waitForAddParamMetadata(target);

			setSelectValue(target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]'), 'threshold');
			clickByTestId(target, 'add-param-button');
			await flush();

			const numericInputs = Array.from(target.querySelectorAll<HTMLInputElement>('input[type="number"]'));
			expect(numericInputs.some((input) => input.value === '0.75')).toBe(true);
		});

		it('sends expanded params when saving after adding a param', async () => {
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
						custom_note: 'keep this draft note',
					},
				}),
			);
			backtestingMocks.updateStrategyDefaultParams.mockResolvedValue({
				ok: true,
				strategy_id: 'S0001',
				params: {
					fast: 12,
					custom_note: 'keep this draft note',
					threshold: 0.75,
				},
			});

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.querySelector('[data-testid="add-param-select"]') !== null);
			await waitForAddParamMetadata(target);

			setSelectValue(target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]'), 'threshold');
			clickByTestId(target, 'add-param-button');
			await flush();

			clickButtonByText(target, 'Save');
			await waitForCondition(() => backtestingMocks.updateStrategyDefaultParams.mock.calls.length > 0);

			// Save now also persists the execution profile under params.execution_profile
			// (the canonical home the optimizer/gauntlet read), alongside the alpha params.
			expect(backtestingMocks.updateStrategyDefaultParams).toHaveBeenCalledWith('S0001', expect.objectContaining({
				fast: 12,
				custom_note: 'keep this draft note',
				threshold: 0.75,
				execution_profile: expect.any(Object),
			}), { pinnedBacktestId: null });
		});

		it('disables Add Param controls when the draft already contains every supported param', async () => {
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
						slow: 26,
						signal: 9,
						threshold: 0.75,
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.textContent?.includes('All supported params from') ?? false);

			const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
			expect(addParamSelect).not.toBeNull();
			expect(addParamSelect?.disabled).toBe(true);
			expect(Array.from(addParamSelect?.options ?? []).map((option) => option.value)).toEqual(['']);
		});

		it('shows the metadata-unavailable fallback state when prebuilt strategy metadata cannot be loaded', async () => {
			apiMocks.getPrebuiltStrategies.mockRejectedValueOnce(new Error('metadata unavailable'));
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.querySelector('[data-testid="add-param-select"]') !== null);

			const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
			expect(addParamSelect).not.toBeNull();
			expect(addParamSelect?.disabled).toBe(true);
			expect(Array.from(addParamSelect?.options ?? []).map((option) => option.value)).toEqual(['']);
			expect(target.textContent).toContain('No matching prebuilt strategy metadata was found for this container.');
			expect(target.querySelector('[data-testid="add-param-button"]')?.getAttribute('disabled')).not.toBeNull();
		});

		it('renders the container UI before prebuilt metadata finishes loading', async () => {
			const prebuiltRequest = deferred<Record<string, unknown>>();
			apiMocks.getPrebuiltStrategies.mockReturnValue(prebuiltRequest.promise);
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
					},
				}),
			);

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.textContent?.includes('Gauntlet Parameters') ?? false);

			expect(target.textContent).toContain('Gauntlet Parameters');
			expect(target.textContent).not.toContain('Loading container...');
			const addParamSelect = target.querySelector('[data-testid="add-param-select"]') as HTMLSelectElement | null;
			expect(addParamSelect).not.toBeNull();
			expect(addParamSelect?.disabled).toBe(true);

			prebuiltRequest.resolve(buildPrebuiltStrategies());
			await flush();
		});

		it('keeps the newest prebuilt metadata when successive container loads overlap', async () => {
			const staleMetadataRequest = deferred<Record<string, unknown>>();
			apiMocks.getPrebuiltStrategies
				.mockReturnValueOnce(staleMetadataRequest.promise)
				.mockResolvedValueOnce(buildPrebuiltStrategies({
					slow: { type: 'number', default: 26, min: 1, max: 100, step: 1 },
					signal: { type: 'number', default: 9, min: 1, max: 20, step: 1 },
				}));
			apiMocks.getStrategyContainer.mockResolvedValue(
				buildContainer(['B1001'], {
					params: {
						fast: 12,
					},
				}),
			);
			backtestingMocks.updateStrategyDefaultParams.mockResolvedValue({
				ok: true,
				strategy_id: 'S0001',
				params: {
					fast: 13,
				},
			});

			app = mount(StrategyDetailPage, { target });
			await openGauntletParamsPanel(target);
			await waitForCondition(() => target.textContent?.includes('Gauntlet Parameters') ?? false);

			const fastInput = target.querySelector<HTMLInputElement>('input[type="number"]');
			setInputValue(fastInput, '13');
			await flush();

			clickButtonByText(target, 'Save');
			await waitForCondition(() => apiMocks.getStrategyContainer.mock.calls.length >= 2);
			await waitForCondition(() => apiMocks.getPrebuiltStrategies.mock.calls.length >= 2);
			await waitForCondition(() => {
				const addParamSelect = target.querySelector<HTMLSelectElement>('[data-testid="add-param-select"]');
				return addParamSelect !== null && addParamSelect.disabled === false;
			});

			expect(Array.from(target.querySelectorAll('[data-testid="add-param-select"] option')).map((option) => (option as HTMLOptionElement).value)).toEqual(
				expect.arrayContaining(['slow', 'signal']),
			);
			expect(target.textContent).not.toContain('No matching prebuilt strategy metadata was found for this container.');

			staleMetadataRequest.resolve(buildPrebuiltStrategies({
				threshold: { type: 'number', default: 0.75, min: 0, max: 1, step: 0.05 },
			}));
			await flush();

			const finalOptionValues = Array.from(
				target.querySelectorAll<HTMLOptionElement>('[data-testid="add-param-select"] option'),
			).map((option) => option.value);
			expect(finalOptionValues).toEqual(expect.arrayContaining(['slow', 'signal']));
			expect(finalOptionValues).not.toContain('threshold');
		});
	});

	it('includes parsed definition_json when submitting container backtests', async () => {
		const definition = buildRuleBlobDefinition();
		const container = buildContainer(['B1001']);
		(container.strategy as Record<string, unknown>).definition_json = JSON.stringify(definition);
		(container.configuration as Record<string, unknown>).params = definition;

		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(container)
			.mockResolvedValueOnce(container);
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-2', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickButtonByText(target, 'Run the Gauntlet');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			strategy_id: 'S0001',
			definition_json: definition,
		}), { background: true });
	});

	it('reruns a historical backtest with edited row parameters', async () => {
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B1001']));
		apiMocks.submitBacktest.mockResolvedValue({ job_id: 'JOB-RERUN-1', status: 'succeeded' });
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'edit-backtest-params-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-param-editor-B1001"]') !== null);

		const firstNumberInput = target.querySelector<HTMLInputElement>('[data-testid="backtest-param-editor-B1001"] input[type="number"]');
		setInputValue(firstNumberInput, '15');
		await flush();

		clickByTestId(target, 'rerun-backtest-params-B1001');
		await waitForCondition(() => apiMocks.submitBacktest.mock.calls.length > 0);

		expect(apiMocks.submitBacktest).toHaveBeenCalledWith(expect.objectContaining({
			strategy_id: 'S0001',
			strategy_name: 'BTC-MACD-S0001',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			start: '2025-03-11T00:00:00Z',
			end: '2026-03-11T00:00:00Z',
			params: {
				fast: 15,
				slow: 26,
				signal: 9,
			},
		}), { background: true });
	});

	it('merges optimization base params before setting defaults', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(
			buildContainer([], {
				optimizations: [
					buildHistoryItem('OPT2001', {
						result_type: 'optimization',
						metrics: {
							best_params: {
								fast: 15,
								signal: 7,
							},
						},
						config: {
							base_params: {
								fast: 12,
								slow: 26,
								signal: 9,
								regime: 200,
							},
							start: '2025-03-11T00:00:00Z',
							end: '2026-03-11T00:00:00Z',
						},
					}),
				],
			}),
		);
		apiMocks.getResult.mockResolvedValue(
			buildResult('OPT2001', {
				result_type: 'optimization',
				metrics: {
					best_params: {
						fast: 15,
						signal: 7,
					},
					total_return_pct: 9.1,
					annualized_return_pct: 12.4,
				},
				config: {
					base_params: {
						fast: 12,
						slow: 26,
						signal: 9,
						regime: 200,
					},
					start: '2025-03-11T00:00:00Z',
					end: '2026-03-11T00:00:00Z',
				},
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await openOptimizationHistory(target);

		clickByTestId(target, 'optimization-row-OPT2001');
		await waitForCondition(() => target.textContent?.includes('Set As Default') ?? false);

		clickButtonByText(target, 'Set As Default');
		await waitForCondition(() => backtestingMocks.updateStrategyDefaultParams.mock.calls.length > 0);

		expect(backtestingMocks.updateStrategyDefaultParams).toHaveBeenCalledWith('S0001', {
			fast: 15,
			slow: 26,
			signal: 7,
			regime: 200,
		}, { pinnedBacktestId: null });
	});

	it('sets defaults from the current backtest row draft', async () => {
		apiMocks.getStrategyContainer
			.mockResolvedValueOnce(buildContainer(['B1001']))
			.mockResolvedValueOnce(buildContainer(['B1001']));
		backtestingMocks.updateStrategyDefaultParams.mockResolvedValue({
			ok: true,
			strategy_id: 'S0001',
			params: {
				fast: 15,
				slow: 26,
				signal: 9,
			},
		});

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'edit-backtest-params-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="backtest-param-editor-B1001"]') !== null);

		const firstNumberInput = target.querySelector<HTMLInputElement>('[data-testid="backtest-param-editor-B1001"] input[type="number"]');
		setInputValue(firstNumberInput, '15');
		await flush();

		clickByTestId(target, 'set-default-backtest-params-B1001');
		await waitForCondition(() => backtestingMocks.updateStrategyDefaultParams.mock.calls.length > 0);

		expect(backtestingMocks.updateStrategyDefaultParams).toHaveBeenCalledWith('S0001', {
			fast: 15,
			slow: 26,
			signal: 9,
		}, { pinnedBacktestId: 'B1001' });
	});

	it('expands the selected robustness runner from gauntlet status tiles', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));

		app = mount(StrategyDetailPage, { target });
		await openRobustnessTab(target);
		await waitForCondition(() => target.querySelector('[data-testid="gauntlet-test-monte_carlo"]') !== null);

		// All five runner headers render as accordions; only the selected test starts expanded.
		expect(target.textContent).toContain('Walk-Forward Analysis');
		expect(target.textContent).toContain('Monte Carlo Simulation');
		expect(target.querySelector('[data-testid="runner-body-walk_forward"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="runner-body-monte_carlo"]')).toBeNull();
		expect(target.querySelector('[data-testid="runner-body-param_jitter"]')).toBeNull();

		clickByTestId(target, 'gauntlet-test-monte_carlo');
		await waitForCondition(() => target.querySelector('[data-testid="runner-body-monte_carlo"]') !== null);

		clickByTestId(target, 'gauntlet-test-parameter_jitter');
		await waitForCondition(() => target.querySelector('[data-testid="runner-body-param_jitter"]') !== null);
	});

	it('uses backend promotion readiness instead of deriving it from the composite score', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getGauntletStatus.mockResolvedValue({
			...gauntletStatus,
			composite_robustness_score: 10,
			min_robustness_score: 60,
			missing_required: [],
			ready_for_paper: true,
			promotion_reason: 'Passed robustness gauntlet',
		});

		app = mount(StrategyDetailPage, { target });
		await openRobustnessTab(target);
		await waitForCondition(() => target.querySelector('[data-testid="gauntlet-ready-for-paper"]') !== null);

		expect(target.textContent).toContain('Backend promotion gate passed');
		expect(target.textContent).not.toContain('composite 10.0 is below');
	});

	it('surfaces the backend promotion rejection reason', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getGauntletStatus.mockResolvedValue({
			...gauntletStatus,
			missing_required: [],
			ready_for_paper: false,
			promotion_reason: 'Cost stress verdict failed under current Settings',
		});

		app = mount(StrategyDetailPage, { target });
		await openRobustnessTab(target);
		await waitForCondition(() => target.querySelector('[data-testid="gauntlet-promotion-blocked"]') !== null);

		expect(target.textContent).toContain('Cost stress verdict failed under current Settings');
	});

	it('marks the gauntlet status tile with the completed runner verdict', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		backtestingMocks.submitWalkForwardRobustness.mockResolvedValue({
			job_id: 'JOB-WF-FAIL',
			status: 'running',
			result_id: 'WF-FAIL',
		});
		apiMocks.getJob.mockResolvedValue({
			id: 'JOB-WF-FAIL',
			type: 'walk_forward',
			status: 'succeeded',
			created_at: '2026-04-23T12:00:00Z',
			updated_at: '2026-04-23T12:01:00Z',
			result_id: 'WF-FAIL',
			strategy_id: 'S0001',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			error: null,
		});
		backtestingMocks.getRobustnessResult.mockResolvedValue({
			result_id: 'WF-FAIL',
			strategy_id: 'S0001',
			result_type: 'walk_forward',
			symbol: 'BTC/USDT',
			timeframe: '1h',
			start_date: '2025-04-23T00:00:00Z',
			end_date: '2026-04-23T00:00:00Z',
			created_at: '2026-04-23T12:01:00Z',
			deleted_at: null,
			status: 'succeeded',
			error: null,
			metrics: { verdict: 'FAIL' },
			config: {
				status: 'succeeded',
				job_id: 'JOB-WF-FAIL',
				completed_at: '2026-04-23T12:01:00Z',
			},
			payload: {
				verdict: 'FAIL',
				avg_is_sharpe: 0,
				avg_oos_sharpe: 0,
				degradation: 1,
				aggregate_oos: { total_trades: 1 },
				splits: [],
			},
		});

		app = mount(StrategyDetailPage, { target });
		await openRobustnessTab(target);
		await waitForCondition(() => target.querySelector('[data-testid="gauntlet-test-verdict-walk_forward"]') !== null);
		expect(target.querySelector('[data-testid="gauntlet-test-verdict-walk_forward"]')?.textContent).toContain('OFF');

		clickButtonByText(target, 'Run WFA');
		await waitForCondition(() =>
			target.querySelector('[data-testid="gauntlet-test-verdict-walk_forward"]')?.textContent?.includes('FAIL') ?? false,
		);

		expect(target.querySelector('[data-testid="gauntlet-test-verdict-walk_forward"]')?.textContent).toContain('FAIL');
		expect(target.textContent).toContain('1 / 5 completed');
	});

	it('renders the strategy growth curve from closed execution trades on Paper & live', async () => {
		const container = buildContainer(['B1001']);
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'T1',
				asset: 'BTC',
				direction: 'long',
				status: 'CLOSED',
				execution_type: 'paper_challenger',
				entry_price: 100,
				pnl: 120,
				pnl_usd: 120,
				pnl_pct: 1.2,
				opened_at: '2026-03-01T00:00:00Z',
				closed_at: '2026-03-02T00:00:00Z',
			},
			{
				id: 'T2',
				asset: 'BTC',
				direction: 'short',
				status: 'CLOSED',
				execution_type: 'paper_challenger',
				entry_price: 110,
				pnl: -45,
				pnl_usd: -45,
				pnl_pct: -0.4,
				opened_at: '2026-03-03T00:00:00Z',
				closed_at: '2026-03-04T00:00:00Z',
			},
			{
				id: 'T3',
				asset: 'BTC',
				direction: 'long',
				status: 'OPEN',
				execution_type: 'paper_challenger',
				entry_price: 111,
				pnl: null,
				opened_at: '2026-03-05T00:00:00Z',
				closed_at: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-growth-card"]') !== null);

		const card = target.querySelector('[data-testid="overview-growth-card"]');
		// The open trade is excluded; total = +120 - 45 = +$75.00 across 2 closed trades.
		expect(card?.textContent).toContain('2 closed trades');
		expect(card?.textContent).toContain('+$75.00');
		// All closed trades are paper -> the curve is the $10k paper book equity.
		expect(card?.textContent).toContain('Paper book equity');
		const chartStub = card?.querySelector('[data-testid="equity-chart-stub"]');
		expect(chartStub).not.toBeNull();
		// Anchor point at the earliest open + one point per closed trade.
		expect(chartStub?.getAttribute('data-points')).toBe('3');
		expect(chartStub?.getAttribute('data-drawdown')).toBe('yes');
	});

	it('shows the growth empty state when the strategy has no closed trades', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-growth-card"]') !== null);

		expect(target.querySelector('[data-testid="overview-growth-card"]')?.textContent).toContain(
			'No closed paper/live trades yet',
		);
	});

	it('keeps an unresolved live close visible without plotting a gross gain', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getStrategyExecutionGrowth.mockResolvedValue({
			ok: true, strategy_id: 'S0001',
			trades: [
				{ closed_at: '2026-01-01T12:00:00Z', execution_type: 'live', pnl: 1, net_pnl_usd: -1, measurement_status: 'complete' },
				{ closed_at: '2026-01-02T12:00:00Z', execution_type: 'live', pnl: 30, net_pnl_usd: null, measurement_status: 'unavailable' },
			],
		});
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.textContent?.includes('1 of 2 closes measured') ?? false);
		const card = target.querySelector('[data-testid="overview-growth-card"]');
		expect(card?.textContent).toContain('Growth unavailable');
		expect(card?.querySelector('[data-testid="equity-chart-stub"]')).toBeNull();
		const summary = target.querySelector('[data-testid="execution-summary-live"]');
		expect(summary?.textContent).toContain('Unavailable');
		expect(summary?.textContent).not.toContain('+$31.00');
	});

	it('uses settled net, fees and funding in the execution table, fallback summary and parity', async () => {
		const container = buildContainer(['B1001']);
		(container.execution as Record<string, unknown>).trades = [{
			id: 'verified', status: 'CLOSED', execution_type: 'live', closed_at: '2026-03-02T00:00:00Z',
			leverage: 2, pnl_usd: 1, pnl_pct: 0.02, net_pnl_pct: 0.0188, fees_pct: 0.0012,
			net_pnl_usd: -0.28, measurement_status: 'complete', measured_return: -0.0056, return_basis: 'margin',
			measured_fee_fraction: 0.0016, measured_funding_fraction: 0.024,
		}];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		lifecycleMocks.getStrategyExecutionGrowth.mockRejectedValue(new Error('offline'));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-closed-trades"]') !== null);
		const table = target.querySelector('[data-testid="execution-closed-trades"]')?.textContent;
		for (const text of ['-$0.28', '-0.56%', 'margin', '0.160%', '2.400%']) expect(table).toContain(text);
		expect(table).not.toContain('1.88%');
		expect(table).not.toContain('0.120%');
		expect(target.querySelector('[data-testid="execution-summary-live"]')?.textContent).toContain('-0.560%');
		const parity = target.querySelector('[data-testid="overview-parity-card"]')?.textContent;
		expect(parity).toContain('2.560%');
		expect(parity).toContain('fees 0.160%');
	});

	it('keeps a measured zero and a funding credit separate from stale or excluded closes', async () => {
		const container = buildContainer(['B1001']);
		const flat = {
			id: 'flat', status: 'CLOSED', execution_type: 'live', closed_at: '2026-03-02T00:00:00Z',
			leverage: 2, net_pnl_usd: 0, measurement_status: 'complete', measured_return: 0, return_basis: 'margin',
			measured_fee_fraction: 0, measured_funding_fraction: -0.002,
		};
		const stale = {
			...flat, id: 'stale', leverage: 9, net_pnl_usd: null, measurement_status: 'unavailable',
			pnl_pct: 0.03, net_pnl_pct: 0.025, fees_pct: 0.005,
		};
		(container.execution as Record<string, unknown>).trades = [
			flat, stale, { ...flat, id: 'test', report_included: 0, measured_fee_fraction: 0.05 },
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-closed-trades"]') !== null);
		const rows = target.querySelectorAll('[data-testid="execution-closed-trades"] tbody tr');
		for (const text of ['0.00%', '0.000%', '-0.200%']) expect(rows[0].textContent).toContain(text);
		expect(rows[1].textContent).toContain('Unavailable');
		expect(rows[1].textContent).not.toContain('%');
		expect(rows[2].textContent).toContain('Excluded');
		expect(rows[2].textContent).not.toContain('%');
		const summary = target.querySelector('[data-testid="execution-summary-live"]')?.textContent;
		expect(summary).toContain('1 of 2 closes measured');
		expect(summary).not.toContain('0.000%');
		const parity = target.querySelector('[data-testid="overview-parity-card"]')?.textContent;
		for (const text of ['-0.200%', 'avg leverage 2.0×', 'n=1']) expect(parity).toContain(text);
	});

	it('keeps measured dollars but omits averages across margin and paper equity returns', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		const close = {
			status: 'CLOSED', execution_type: 'paper', net_pnl_usd: 1, measurement_status: 'complete',
		};
		lifecycleMocks.getStrategyExecutionGrowth.mockResolvedValue({
			ok: true, strategy_id: 'S0001',
			trades: [
				{ ...close, closed_at: '2026-03-02T00:00:00Z', measured_return: 0.01, return_basis: 'margin' },
				{ ...close, closed_at: '2026-03-03T00:00:00Z', measured_return: 0.0001, return_basis: 'equity' },
			],
		});
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-summary-paper"]') !== null);
		const summary = target.querySelector('[data-testid="execution-summary-paper"]')?.textContent;
		expect(summary).toContain('+$2.00');
		expect(summary).toContain('Avg Net —');
	});

	it('withholds lifetime growth if the history request fails and only a recent page is available', async () => {
		const container = buildContainer(['B1001']);
		Object.assign(container.execution as Record<string, unknown>, {
			trades_truncated: true,
			trades: [{ status: 'CLOSED', closed_at: '2026-01-01T12:00:00Z', execution_type: 'live', pnl: 30, net_pnl_usd: 30 }],
		});
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		lifecycleMocks.getStrategyExecutionGrowth.mockRejectedValue(new Error('offline'));
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-growth-card"]') !== null);
		const card = target.querySelector('[data-testid="overview-growth-card"]');
		expect(card?.textContent).toContain('Full trade history unavailable');
		expect(card?.querySelector('[data-testid="equity-chart-stub"]')).toBeNull();
		expect(target.querySelector('[data-testid="execution-summary-live"]')).toBeNull();
	});

	it('does not drop an undated close to draw a misleading growth curve', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getStrategyExecutionGrowth.mockResolvedValue({
			ok: true, strategy_id: 'S0001',
			trades: [
				{ status: 'CLOSED', closed_at: '2026-01-01T12:00:00Z', execution_type: 'live', net_pnl_usd: 20 },
				{ status: 'CLOSED', closed_at: null, execution_type: 'live', net_pnl_usd: -50 },
			],
		});
		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-growth-card"]') !== null);
		const card = target.querySelector('[data-testid="overview-growth-card"]');
		expect(card?.textContent).toContain('missing a valid close time');
		expect(card?.querySelector('[data-testid="equity-chart-stub"]')).toBeNull();
	});

	it('prefers the uncapped execution-growth endpoint over the container trade slice', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getStrategyExecutionGrowth.mockResolvedValue({
			ok: true,
			strategy_id: 'S0001',
			trades: [
				{ closed_at: '2026-01-02T00:00:00Z', opened_at: '2026-01-01T00:00:00Z', pnl: 50, execution_type: 'paper_challenger' },
				{ closed_at: '2026-01-04T00:00:00Z', opened_at: '2026-01-03T00:00:00Z', pnl: -20, execution_type: 'paper_challenger' },
				{ closed_at: '2026-01-06T00:00:00Z', opened_at: '2026-01-05T00:00:00Z', pnl: 30, execution_type: 'paper_challenger' },
			],
		});

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() =>
			target.querySelector('[data-testid="overview-growth-card"] [data-testid="equity-chart-stub"]') !== null,
		);

		const card = target.querySelector('[data-testid="overview-growth-card"]');
		expect(card?.textContent).toContain('3 closed trades');
		expect(card?.textContent).toContain('+$60.00');
		// Anchor point + one point per closed trade from the endpoint series.
		expect(card?.querySelector('[data-testid="equity-chart-stub"]')?.getAttribute('data-points')).toBe('4');
	});

	it('marks lifecycle events inside the growth window as chart annotations', async () => {
		const container = buildContainer(['B1001']);
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'T1', asset: 'BTC', direction: 'long', status: 'CLOSED', execution_type: 'paper_challenger',
				pnl: 120, pnl_usd: 120, opened_at: '2026-03-01T00:00:00Z', closed_at: '2026-03-02T00:00:00Z',
			},
			{
				id: 'T2', asset: 'BTC', direction: 'short', status: 'CLOSED', execution_type: 'paper_challenger',
				pnl: -45, pnl_usd: -45, opened_at: '2026-03-03T00:00:00Z', closed_at: '2026-03-04T00:00:00Z',
			},
		];
		(container.events as Record<string, unknown>[]) = [
			{
				id: 'E1', strategy_id: 'S0001', from_state: 'gauntlet', to_state: 'paper', actor: 'brain',
				reason: null, idempotency_key: null, created_at: '2026-03-03T12:00:00Z',
				owner_from: null, owner_to: null, details_json: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() =>
			target.querySelector('[data-testid="overview-growth-card"] [data-testid="equity-chart-stub"]') !== null,
		);

		const chartStub = target.querySelector('[data-testid="overview-growth-card"] [data-testid="equity-chart-stub"]');
		expect(chartStub?.getAttribute('data-annotations')).toBe('1');
	});

	it('shows the Backtest↔Reality parity card from recorded slippage and cost drag', async () => {
		const container = buildContainer(['B1001']);
		// Live rows record fees separately (fees_pct), so gross − net is a measured cost.
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'T1', asset: 'BTC', direction: 'long', status: 'CLOSED', execution_type: 'live',
				pnl_usd: 100, pnl_pct: 0.052, net_pnl_pct: 0.05, fees_pct: 0.0018, leverage: 2,
				entry_slippage_bps: 6, exit_slippage_bps: 2,
				opened_at: '2026-03-01T00:00:00Z', closed_at: '2026-03-02T00:00:00Z',
			},
			{
				id: 'T2', asset: 'BTC', direction: 'long', status: 'CLOSED', execution_type: 'live',
				pnl_usd: -40, pnl_pct: -0.02, net_pnl_pct: -0.022, fees_pct: 0.0018, leverage: 2,
				entry_slippage_bps: 2, exit_slippage_bps: -1,
				opened_at: '2026-03-03T00:00:00Z', closed_at: '2026-03-04T00:00:00Z',
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-parity-metrics"]') !== null);

		const card = target.querySelector('[data-testid="overview-parity-card"]');
		// Avg entry slippage (6+2)/2 = +4.0 bps, exit (2-1)/2 = +0.5 bps.
		expect(card?.textContent).toContain('+4.0 bps');
		expect(card?.textContent).toContain('+0.5 bps');
		// Cost drag: ((0.052-0.05)+( -0.02 - -0.022))/2 = 0.002 → 0.200%.
		expect(card?.textContent).toContain('0.200%');
		expect(card?.textContent).toContain('live fills · avg leverage 2.0×');
	});

	it('marks stale gauntlet verdicts with a STALE badge and warning', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getGauntletStatus.mockResolvedValue({
			...gauntletStatus,
			tests: {
				...gauntletStatus.tests,
				walk_forward: { result_id: 'WF-1', status: 'passed', verdict: 'PASS', stale: true },
			},
		});

		app = mount(StrategyDetailPage, { target });
		await openRobustnessTab(target);
		await waitForCondition(() => target.querySelector('[data-testid="gauntlet-test-stale-walk_forward"]') !== null);

		expect(target.querySelector('[data-testid="gauntlet-test-stale-walk_forward"]')?.textContent).toContain('Stale');
		expect(target.querySelector('[data-testid="gauntlet-stale-warning"]')?.textContent).toContain('Params changed');
	});

	it('renders readiness progress bars from the numeric extra payload', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		lifecycleMocks.getPromotionReadiness.mockResolvedValue({
			ready: false,
			strategy_id: 'S0001',
			steps: [
				{
					name: 'validation_artifacts',
					status: 'failed',
					detail: 'Insufficient paper trades: 6/10',
					actionable: null,
					extra: { current: 6, threshold: 10, direction: 'gte', unit: 'trades' },
				},
			],
		});

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() =>
			target.querySelector('[data-testid="readiness-progress-validation_artifacts"]') !== null,
		);

		const progress = target.querySelector('[data-testid="readiness-progress-validation_artifacts"]');
		expect(progress?.textContent).toContain('6 trades');
		expect(progress?.textContent).toContain('target 10 trades');
	});

	it('shows rich closed/open trade views and manual close on the Execution tab', async () => {
		const container = buildContainer(['B1001']);
		(container.strategy as Record<string, unknown>).paper_session_id = 'PS-1';
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'T-CLOSED', asset: 'BTC', direction: 'long', status: 'CLOSED', execution_type: 'paper_challenger',
				fill_entry_price: 100.5, fill_exit_price: 105.9,
				pnl_usd: 120, pnl_pct: 0.0518, net_pnl_pct: 0.0512, fees_pct: 0.0018,
				entry_slippage_bps: 4.2, exit_slippage_bps: -1.1,
				signal_data: JSON.stringify({ close_reason: 'take_profit' }),
				opened_at: '2026-03-01T00:00:00Z', closed_at: '2026-03-02T00:00:00Z',
			},
			{
				id: 'T-OPEN', asset: 'BTC', direction: 'short', status: 'OPEN', execution_type: 'paper_challenger',
				entry_price: 100, size: 0.5, leverage: 3,
				signal_data: JSON.stringify({ stop_loss: 95.5, take_profit: 120.25 }),
				opened_at: '2026-03-05T00:00:00Z', closed_at: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-closed-trades"]') !== null);

		// Summary strip aggregates the closed trade.
		expect(target.querySelector('[data-testid="execution-summary-strip"]')?.textContent).toContain('+$120.00');
		// Fraction fields are scaled to percent for display.
		const closedTable = target.querySelector('[data-testid="execution-closed-trades"]');
		expect(closedTable?.textContent).toContain('5.12%');
		expect(closedTable?.textContent).toContain('0.180%');
		expect(closedTable?.textContent).toContain('+4.2 bps');
		expect(closedTable?.textContent).toContain('-1.1 bps');
		expect(closedTable?.textContent).toContain('take profit');
		// Open position shows the in-code stop/target from signal_data + close control.
		const openTable = target.querySelector('[data-testid="execution-open-trades"]');
		expect(openTable?.textContent).toContain('95.5000');
		expect(openTable?.textContent).toContain('120.2500');
		expect(target.querySelector('[data-testid="execution-close-position"]')).not.toBeNull();
	});

	it('compares two gauntlet runs with metric deltas and a param diff', async () => {
		const container = buildContainer(['B1001', 'B1002']);
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', { metrics: { sharpe_ratio: 0.4 }, config: { params: { fast: 12, slow: 26, signal: 9 } } }),
			buildHistoryItem('B1002', { metrics: { sharpe_ratio: 0.9 }, config: { params: { fast: 18, slow: 26, signal: 9 } } }),
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		clickByTestId(target, 'compare-select-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="compare-hint"]') !== null);
		clickByTestId(target, 'compare-select-B1002');
		await waitForCondition(() => target.querySelector('[data-testid="run-compare-panel"]') !== null);

		const panel = target.querySelector('[data-testid="run-compare-panel"]');
		expect(panel?.textContent).toContain('A · B1001');
		expect(panel?.textContent).toContain('B · B1002');
		expect(target.querySelector('[data-testid="compare-metrics-table"]')).not.toBeNull();
		// Param diff: only `fast` differs.
		expect(panel?.textContent).toContain('1 changed');
		const diff = target.querySelector('[data-testid="compare-param-diff"]');
		expect(diff?.textContent).toContain('fast');
		expect(diff?.textContent).toContain('12');
		expect(diff?.textContent).toContain('18');
	});

	it('shows the idea the strategy tests when one is attached', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		const ideaButton = () =>
			Array.from(target.querySelectorAll('button')).find((node) => (node.textContent || '').includes('Idea H00001'));
		await waitForCondition(() => ideaButton() !== undefined);

		expect(ideaButton()?.getAttribute('aria-expanded')).toBe('false');
		expect(target.querySelector('a[href^="/hypotheses/"]')).toBeNull();
	});

	// ── 2026-09-29 container review regressions ────────────────────────────────

	it('keeps paper and live books apart in the growth card, parity card and realized summary', async () => {
		const container = buildContainer(['B1001']);
		// A graduated strategy: two live fills (real wallet dollars) after a paper phase
		// on the simulated $10k book. Nulls are missing measurements, not zeros.
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'L1', asset: 'ETH', direction: 'long', status: 'CLOSED', execution_type: 'live',
				pnl_usd: -1.68, pnl: -1.68, pnl_pct: -0.0524, net_pnl_pct: -0.0533, fees_pct: 0.0009, leverage: 2,
				entry_slippage_bps: -6, exit_slippage_bps: null,
				opened_at: '2026-09-20T00:00:00Z', closed_at: '2026-09-21T00:00:00Z',
			},
			{
				id: 'L2', asset: 'ETH', direction: 'long', status: 'CLOSED', execution_type: 'live',
				pnl_usd: 0.93, pnl: 0.93, pnl_pct: 0.0329, net_pnl_pct: 0.0287, fees_pct: 0.0018, leverage: 2,
				entry_slippage_bps: null, exit_slippage_bps: 5.7,
				opened_at: '2026-09-22T00:00:00Z', closed_at: '2026-09-23T00:00:00Z',
			},
			{
				id: 'P1', asset: 'ETH', direction: 'long', status: 'CLOSED', execution_type: 'paper',
				pnl_usd: 130.82, pnl: 130.82, pnl_pct: 0.07, net_pnl_pct: 0.0132, fees_pct: null, leverage: 2,
				entry_slippage_bps: 0, exit_slippage_bps: null,
				opened_at: '2026-07-20T00:00:00Z', closed_at: '2026-07-21T00:00:00Z',
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() =>
			target.querySelector('[data-testid="overview-growth-card"] [data-testid="equity-chart-stub"]') !== null,
		);

		const growth = target.querySelector('[data-testid="overview-growth-card"]')?.textContent ?? '';
		// Live only: −1.68 + 0.93. The paper trade's +$130.82 is never added to live dollars.
		expect(growth).toContain('-$0.75');
		expect(growth).toContain('2 closed trades');
		expect(growth).toContain('1 closed paper trade left out');

		const parity = target.querySelector('[data-testid="overview-parity-card"]')?.textContent ?? '';
		expect(parity).toContain('live fills');
		// Entry slippage averages only the live fill that recorded one (L1 −6); exit only L2.
		expect(parity).toContain('-6.0 bps');
		expect(parity).toContain('+5.7 bps');
		// Cost drag from the live rows' recorded fees: (0.09% + 0.42%) / 2.
		expect(parity).toContain('0.255%');

		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-summary-live"]') !== null);
		expect(target.querySelector('[data-testid="execution-summary-live"]')?.textContent).toContain('-$0.75');
		expect(target.querySelector('[data-testid="execution-summary-paper"]')?.textContent).toContain('+$130.82');
	});

	it('does not report paper cost drag or a still-open trade as measured zeros', async () => {
		const container = buildContainer(['B1001']);
		// Paper rows book PnL net of the modeled fee (pnl_pct == net_pnl_pct, no fees_pct).
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'P1', asset: 'SOL', direction: 'long', status: 'CLOSED', execution_type: 'paper',
				pnl_usd: 26.78, pnl_pct: 0.0027, net_pnl_pct: 0.0027, fees_pct: null, leverage: 1,
				entry_slippage_bps: -30.1, exit_slippage_bps: null,
				opened_at: '2026-09-24T00:00:00Z', closed_at: '2026-09-28T00:00:00Z',
			},
			{
				id: 'P2', asset: 'SOL', direction: 'long', status: 'CLOSED', execution_type: 'paper',
				pnl_usd: 58.49, pnl_pct: 0.0059, net_pnl_pct: 0.0059, fees_pct: null, leverage: 1,
				entry_slippage_bps: -18.1, exit_slippage_bps: -2.6,
				opened_at: '2026-09-20T00:00:00Z', closed_at: '2026-09-23T00:00:00Z',
			},
			{
				id: 'P3', asset: 'SOL', direction: 'long', status: 'OPEN', execution_type: 'paper',
				pnl_usd: null, pnl_pct: null, net_pnl_pct: null, fees_pct: null, leverage: 1,
				entry_slippage_bps: 0, exit_slippage_bps: null,
				opened_at: '2026-09-29T00:00:00Z', closed_at: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="overview-parity-metrics"]') !== null);

		const parity = target.querySelector('[data-testid="overview-parity-card"]')?.textContent ?? '';
		expect(target.querySelector('[data-testid="overview-parity-cost-unmeasured"]')?.textContent).toContain(
			'paper books PnL net of the modeled fee',
		);
		expect(parity).not.toContain('0.000%');
		// Exit slippage: only P2 recorded one; the open trade has no exit at all.
		expect(parity).toContain('-2.6 bps');
	});

	it('offers Close Position from the strategy id when the container carries no paper session id', async () => {
		const container = buildContainer(['B1001']);
		(container.execution as Record<string, unknown>).trades = [
			{
				id: 'T-OPEN', asset: 'SOL', direction: 'long', status: 'OPEN', execution_type: 'paper',
				entry_price: 119.49, size: 13.76, leverage: 1, entry_slippage_bps: 0,
				signal_data: JSON.stringify({ stop_loss: 112.25, take_profit: null }),
				opened_at: '2026-09-29T08:20:58Z', closed_at: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		paperMocks.closePaperPosition.mockResolvedValue({});

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-execution"]') !== null);
		clickByTestId(target, 'strategy-tab-execution');
		await waitForCondition(() => target.querySelector('[data-testid="execution-close-position"]') !== null);

		const openTable = target.querySelector('[data-testid="execution-open-trades"]')?.textContent ?? '';
		expect(openTable).toContain('112.2500');
		// A missing take-profit is "none", not a 0 price.
		expect(openTable).not.toContain('0.0000');

		clickByTestId(target, 'execution-close-position');
		await waitForCondition(() => paperMocks.closePaperPosition.mock.calls.length > 0);
		expect(paperMocks.closePaperPosition).toHaveBeenCalledWith('S0001', 'Manual close from strategy container');
	});

	it('reads engine fractions in the result viewer and shows the window that actually ran', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) =>
			buildResult(resultId, {
				start: '2020-12-23T06:00:00+00:00',
				end: '2025-12-31T23:00:00+00:00',
				metrics: {
					annualized_return_pct: undefined,
					total_return_pct: undefined,
					total_return: 0.26914,
					max_drawdown_pct: undefined,
					max_drawdown: 0.10114,
					win_rate: 0.5385,
					total_trades: 39,
					profit_factor: 1.76,
					sharpe_ratio: 2.7,
					sortino_ratio: 5.56,
					monthly_return_pct: 0.06697,
					avg_trade_pct: 0.00402,
					avg_bars_held: 36,
					in_sample: { annualized_return_pct: 0.60762, sharpe: 1.52, win_rate: 0.45 },
					out_of_sample: { annualized_return_pct: 1.17357, sharpe: 2.7, win_rate: 0.5385 },
				},
				config: { start: '2021-09-27T00:00:00.000Z', end: '2026-09-27T00:00:00.000Z' },
				trades: [
					{
						entry_time: '2024-07-03 21:00:00+00:00', entry_price: 3258.05,
						exit_time: '2024-07-04 00:00:00+00:00', exit_price: 3310.31,
						pnl: -107.9, return_pct: -1.079, direction: 'short', bars_held: 3,
					},
				],
			}),
		);
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);
		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-cagr"]') !== null);

		// A CAGR above 100% stored as a fraction (1.17357) is 117.36%, not "1.17%".
		expect(target.querySelector('[data-testid="selected-result-cagr"]')?.textContent).toContain('117.36%');
		expect(target.querySelector('[data-testid="selected-result-in-sample-cagr"]')?.textContent).toContain('60.76%');
		const risk = target.querySelector('[data-testid="selected-result-risk-metrics"]')?.textContent ?? '';
		expect(risk).toContain('6.70%');
		expect(risk).toContain('0.40%');
		expect(risk).toContain('36.0 bars');
		const window = target.querySelector('[data-testid="selected-result-window"]')?.textContent ?? '';
		expect(window).toContain('Dec 23, 2020');
		expect(window).toContain('Dec 31, 2025');
		expect(target.querySelector('[data-testid="selected-result-requested-window"]')?.textContent).toContain('Sep 27, 2021');

		const tradesTable = target.querySelector('div[data-testid="selected-result-trades"]')?.textContent ?? '';
		expect(tradesTable).toContain('-$107.90');
		expect(tradesTable).toContain('2024-07-03 21:00');
		// No trade carries MAE/MFE, so the columns are not drawn.
		expect(tradesTable).not.toContain('MAE%');
	});

	it('shows window dates in UTC', async () => {
		const container = buildContainer(['B1001']);
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', { start_date: '2025-01-01T00:00:00Z', end_date: '2025-12-31T23:00:00Z' }),
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const row = target.querySelector('[data-testid="backtest-row-B1001"]')?.textContent ?? '';
		expect(row).toContain('Jan 1, 2025');
		expect(row).not.toContain('Dec 31, 2024');
	});

	it('opening an optimization run leaves the Gauntlet draft alone and shows its detail only under Parameters', async () => {
		const optimization = buildHistoryItem('OPT1', {
			result_type: 'optimization',
			symbol: 'ETH/USDT',
			timeframe: '4h',
			start_date: '2024-01-01T00:00:00Z',
			end_date: '2024-06-01T00:00:00Z',
			config: { params: { fast: 30, slow: 60, signal: 12 }, best_params: { fast: 30 } },
		});
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001'], { optimizations: [optimization] }));
		apiMocks.getResult.mockImplementation(async (resultId: string) =>
			buildResult(resultId, { result_type: 'optimization', symbol: 'ETH/USDT', timeframe: '4h' }),
		);
		apiMocks.getResultChartContext.mockImplementation(async (resultId: string) => buildChartContext(resultId));

		app = mount(StrategyDetailPage, { target });
		await openOptimizationHistory(target);
		clickByTestId(target, 'optimization-row-OPT1');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-metrics-strip"]') !== null);

		// The detail renders below the optimization list, after the optimization heading.
		const heading = target.querySelector('[data-testid="runs-optimization-heading"]');
		const strip = target.querySelector('[data-testid="selected-result-metrics-strip"]');
		expect(heading && strip ? heading.compareDocumentPosition(strip) & Node.DOCUMENT_POSITION_FOLLOWING : 0).toBeTruthy();

		// The Gauntlet form on Backtests keeps the container's market and window, and the
		// optimization's detail belongs to Parameters only.
		clickByTestId(target, 'strategy-tab-runs');
		await waitForCondition(() => target.querySelector('#container-backtest-symbol') !== null);
		expect((target.querySelector('#container-backtest-symbol') as HTMLInputElement | null)?.value).toBe('BTC/USDT');
		expect((target.querySelector('#container-backtest-start') as HTMLInputElement | null)?.value).toBe('2025-03-11');
		expect(target.querySelector('[data-testid="selected-result-metrics-strip"]')).toBeNull();
		clickByTestId(target, 'strategy-tab-robustness');
		await waitForCondition(() => target.querySelector('[data-testid="selected-result-metrics-strip"]') === null);
		clickByTestId(target, 'strategy-tab-summary');
		await tick();
		expect(target.querySelector('[data-testid="selected-result-metrics-strip"]')).toBeNull();
	});

	it('labels the per-run OOS/IS retention and never reads a stamped composite into it', async () => {
		const container = buildContainer(['B1001']);
		(container.history as Record<string, unknown>).backtests = [
			buildHistoryItem('B1001', { metrics: { robustness: 0.755, composite_robustness_score: 66.57 } }),
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const row = target.querySelector('[data-testid="backtest-row-B1001"]')?.textContent ?? '';
		expect(row).toContain('75.5%');
		expect(row).not.toContain('66.6%');
		expect(target.textContent).toContain('OOS/IS');
		expect(target.textContent).not.toContain('Rob%');
	});

	it('takes stage tooltips and the live kill switch from the configured gate thresholds', async () => {
		const container = buildContainer(['B1001']);
		(container.strategy as Record<string, unknown>).state = 'live_graduated';
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		lifecycleMocks.getPipelineConfig.mockResolvedValue({
			...pipelineThresholds,
			paper_trading: { min_paper_days: 30, min_closed_trades: 50, min_total_return_pct: 0, max_drawdown_pct: 0.15 },
			live_graduated: {
				allocation_schedule: [
					{ week_start: 1, week_end: 2, allocation_pct: 25 },
					{ week_start: 3, week_end: 4, allocation_pct: 50 },
					{ week_start: 5, week_end: 999, allocation_pct: 100 },
				],
				decay_kill_switch_pct: 0.3,
			},
		});

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="overview-live-ramp"]') !== null);

		expect(target.querySelector('[data-testid="overview-live-ramp"]')?.textContent).toContain('Decay kill switch at 30% drawdown');
		const titles = Array.from(target.querySelectorAll('[data-testid="lifecycle-rail"] [title]'), (node) => node.getAttribute('title') ?? '');
		expect(titles.some((title) => title.includes('enough paper trades match the backtest'))).toBe(true);
		expect(titles.some((title) => title.includes('at least 30 days and 50 closed trades'))).toBe(false);
		expect(titles.some((title) => title.includes('25% (wk 1–2) → 50% (wk 3–4) → 100% (wk 5+)'))).toBe(true);
	});

	it('hides contract params from the chips and editor but keeps them on save', async () => {
		const params = { fast: 12, slow: 26, signal: 9, _asset: 'BTC', _timeframe: '1h', _parameter_space: { fast: [8, 12, 16] } };
		const container = buildContainer(['B1001'], { params });
		(container.history as Record<string, unknown>).backtests = [buildHistoryItem('B1001', { config: { params } })];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		backtestingMocks.updateStrategyDefaultParams.mockResolvedValue({ ok: true });

		app = mount(StrategyDetailPage, { target });
		await openBacktestHistory(target);

		const chips = target.querySelector('[data-testid="backtest-param-summary-B1001"]')?.textContent ?? '';
		expect(chips).toContain('fast=12');
		expect(chips).not.toContain('_asset');
		await openGauntletParamsPanel(target);
		expect(target.querySelector('[data-testid="gauntlet-system-params-note"]')?.textContent).toContain('_timeframe');
		const editorKeys = Array.from(
			target.querySelectorAll('[data-testid="backtest-parameter-editor"] span.font-mono'),
			(node) => node.textContent?.trim(),
		);
		expect(editorKeys).toContain('fast');
		expect(editorKeys).not.toContain('_timeframe');

		const fastInput =
			Array.from(target.querySelectorAll<HTMLInputElement>('[data-testid="backtest-parameter-editor"] input[type="number"]')).find(
				(input) => input.value === '12',
			) ?? null;
		setInputValue(fastInput, '14');
		await flush();
		clickByTestId(target, 'backtest-params-save');
		await waitForCondition(() => backtestingMocks.updateStrategyDefaultParams.mock.calls.length > 0);

		const [, saved] = backtestingMocks.updateStrategyDefaultParams.mock.calls[0];
		expect(saved).toMatchObject({ fast: 14, _asset: 'BTC', _timeframe: '1h', _parameter_space: { fast: [8, 12, 16] } });
	});
	it('reports the reference run on Backtests and switches runs from the picker and the history', async () => {
		const container = buildContainer(['B1001', 'B1002']);
		// B1002 is older, so the newest run (B1001) is the reference.
		((container.history as Record<string, Record<string, unknown>[]>).backtests[1]).created_at = '2026-01-01T00:00:00Z';
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		const curve = (start: string, values: number[]) =>
			values.map((equity, index) => ({ timestamp: new Date(Date.parse(start) + index * 20 * 86_400_000).toISOString(), equity }));
		apiMocks.getResult.mockImplementation(async (resultId: string) =>
			buildResult(resultId, {
				metrics: {
					total_return: 0.21,
					in_sample: { total_trades: 30, win_rate: 0.41, sharpe: resultId === 'B1001' ? 1.52 : 0.9, total_return_pct: 0.12, max_drawdown_pct: 0.08, backtest_months: 12 },
					out_of_sample: { total_trades: 2, win_rate: 0.5, sharpe: resultId === 'B1001' ? 2.7 : 1.1, total_return_pct: 0.09, max_drawdown_pct: 0.05, backtest_months: 6 },
				},
				equity_curve: curve('2025-09-01T00:00:00Z', [10000, 10400, 10250, 10900]),
				equity_curve_full: curve('2025-03-01T00:00:00Z', [10000, 10600, 10500, 11200, 11100, 11800, 11700, 12100, 12400, 12200]),
				trades: [
					{ entry_time: '2025-09-02 10:00:00+00:00', exit_time: '2025-09-03 10:00:00+00:00', pnl: 400, return_pct: 4, direction: 'long', bars_held: 24, exit_reason: 'signal' },
					{ entry_time: '2025-10-02 10:00:00+00:00', exit_time: '2025-10-03 10:00:00+00:00', pnl: -150, return_pct: -1.44, direction: 'short', bars_held: 24, exit_reason: 'stop_loss' },
				],
			}),
		);

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-runs"]') !== null);
		clickByTestId(target, 'strategy-tab-runs');
		await waitForCondition(() => target.querySelector('[data-testid="run-stats"]') !== null);

		expect(target.querySelector('[data-testid="run-facts-id"]')?.textContent).toBe('B1001');
		const stats = target.querySelector('[data-testid="run-stats"]')?.textContent ?? '';
		expect(stats).toContain('1.52');
		expect(stats).toContain('2.70');
		expect(target.querySelector('[data-testid="trade-table-summary"]')?.textContent).toContain('2 of 2 trades');
		expect(target.querySelector('[data-testid="monthly-heatmap"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="growth-chart"]')).not.toBeNull();

		const picker = target.querySelector<HTMLSelectElement>('[data-testid="run-facts-select"]');
		expect(picker).not.toBeNull();
		picker!.value = 'B1002';
		picker!.dispatchEvent(new Event('change', { bubbles: true }));
		await waitForCondition(() => target.querySelector('[data-testid="run-facts-id"]')?.textContent === 'B1002');
		await waitForCondition(() => (target.querySelector('[data-testid="run-stats"]')?.textContent ?? '').includes('1.10'));
		expect(apiMocks.getResult).toHaveBeenCalledWith('B1002');

		// Back to the reference by clicking its row in the history: the report follows the opened run.
		clickByTestId(target, 'backtest-row-B1001');
		await waitForCondition(() => target.querySelector('[data-testid="run-facts-id"]')?.textContent === 'B1001');
		expect(target.querySelector('[data-testid="strategy-tab-runs"]')?.getAttribute('aria-pressed')).toBe('true');
	});

	it('keeps the lifecycle history on Activity', async () => {
		const container = buildContainer(['B1001']);
		(container.events as Record<string, unknown>[]) = [
			{
				id: 'E1', strategy_id: 'S0001', from_state: 'gauntlet', to_state: 'paper', actor: 'brain',
				reason: 'Every gate passed', idempotency_key: null, created_at: '2026-03-03T12:00:00Z',
				owner_from: null, owner_to: null, details_json: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-activity"]') !== null);
		clickByTestId(target, 'strategy-tab-activity');
		await waitForCondition(() => target.querySelector('[data-testid="activity-lifecycle-feed"]') !== null);
		expect(target.querySelector('[data-testid="activity-lifecycle-feed"]')?.textContent).toContain('Every gate passed');
	});
	it('builds the Overview verdict and evidence ladder, and the stress matrix, from the stored robustness evidence', async () => {
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001']));
		apiMocks.getResult.mockImplementation(async (resultId: string) =>
			buildResult(resultId, {
				metrics: {
					in_sample: { total_trades: 40, win_rate: 0.4, sharpe: 2.1, total_return_pct: 0.3, backtest_months: 36, start_date: '2021-01-01T00:00:00Z', end_date: '2023-12-31T00:00:00Z' },
					out_of_sample: { total_trades: 7, win_rate: 0.43, sharpe: 1.5, total_return_pct: 0.12, backtest_months: 12, start_date: '2024-01-01T00:00:00Z', end_date: '2024-12-31T00:00:00Z' },
				},
				trades: [900, 400, 300, -100, -120, -80, -50].map((pnl, index) => ({
					entry_time: `2024-0${index + 1}-02 10:00:00+00:00`, exit_time: `2024-0${index + 1}-03 10:00:00+00:00`,
					pnl, return_pct: pnl / 100, direction: 'long', bars_held: 24, exit_reason: pnl < 0 ? 'stop_loss' : 'signal',
				})),
			}),
		);
		lifecycleMocks.getGauntletStatus.mockResolvedValue({
			...gauntletStatus,
			composite_robustness_score: 72.5,
			min_robustness_score: 50,
			deflated_sharpe: { dsr: 0.41, n_trials: 120 },
			tests: {
				walk_forward: { result_id: 'WF-1', status: 'passed', verdict: 'PASS' },
				monte_carlo: { result_id: null, status: 'not_started', verdict: null },
				parameter_jitter: { result_id: 'PJ-1', status: 'passed', verdict: 'PASS' },
				cost_stress: { result_id: 'CS-1', status: 'passed', verdict: 'PASS' },
				regime_split: { result_id: null, status: 'not_started', verdict: null },
			},
			tests_passed: 3,
			tests_total: 5,
		});
		const payloads: Record<string, Record<string, unknown>> = {
			'WF-1': {
				verdict: 'PASS', avg_is_sharpe: 1.2, avg_oos_sharpe: 1.0, verdict_thresholds: { max_degradation: 0.35 },
				splits: [1, 2, 3].map((split) => ({
					split,
					date_range: { split_at: `2024-0${split * 2}-01T00:00:00Z`, end: `2024-0${split * 2 + 1}-01T00:00:00Z` },
					in_sample: { sharpe: 1.2, total_trades: 30 },
					out_of_sample: { sharpe: split === 2 ? -0.4 : 1.4, total_trades: 12, total_return_pct: 0.02 },
				})),
				aggregate_oos: { total_trades: 36, sharpe: 1.0, total_return_pct: 0.2, win_rate: 0.4 },
				baseline_hurdle: { alpha_pct: 8, alpha_t: 1.1, sharpe: { strategy: 1.0, buy_hold: 0.3, trend: 0.2 }, total_return_pct: { strategy: 20, buy_hold: 5, trend: 2 }, status: 'pass' },
			},
			'PJ-1': {
				verdict: 'PASS', pass_rate: 1, verdict_threshold: 0.6, n_iterations: 15, iterations_completed: 4, deadline_hit: true,
				sharpe_values: [1.1, 1.0, 1.2, 0.9], reference_sharpe: 1.1, allowed_degradation: 0.5, jitter_pct: 10,
			},
			'CS-1': {
				verdict: 'PASS', fee_multiplier: 2, slippage_multiplier: 2, degradation_pct: 22.7, verdict_threshold: 0.3,
				original: { sharpe: 1.07, total_return: 0.108, profit_factor: 1.44, total_trades: 43 },
				stressed: { sharpe: 0.82, total_return: 0.081, profit_factor: 1.32, total_trades: 43 },
			},
		};
		backtestingMocks.getRobustnessResult.mockImplementation(async (resultId: string) => ({ result_id: resultId, payload: payloads[resultId] ?? {} }));
		backtestingMocks.getHoldoutSummary.mockResolvedValue({
			state: 'pass',
			max_family_shots: 3,
			result_id: 'HO-1',
			latest: {
				result: {
					verdict: 'PASS',
					family: 'thrust',
					family_shot: 1,
					held_back: { start: '2025-01-01T00:00:00+00:00', end: '2025-09-01T00:00:00+00:00', bars: 5800 },
					out_of_sample: { total_trades: 60, sharpe: 0.5, total_return_pct: 0.09, win_rate: 0.37 },
					baseline_hurdle: { alpha_pct: 13.4, alpha_t: 0.66, sharpe: { strategy: 0.74, buy_hold: 0.1, trend: 0.09 }, total_return_pct: { strategy: 9.1, buy_hold: -9.2, trend: -0.3 }, status: 'pass' },
				},
			},
		});

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="finding-thin"]') !== null);

		expect(target.querySelector('[data-testid="verdict-label"]')?.textContent).toContain('Mixed backtest');
		expect(target.querySelector('[data-testid="verdict-headline"]')?.textContent).toContain('Profitable out of sample and on held-back data');
		expect(target.querySelector('[data-testid="finding-thin"]')?.textContent).toContain('4 of 15 reruns finished');
		expect(target.querySelector('[data-testid="finding-concentration"]')).not.toBeNull();
		expect(target.querySelector('[data-testid="ladder-sharpe-held"]')?.textContent).toContain('0.50');
		expect(target.querySelector('[data-testid="ladder-sharpe-oos"]')?.textContent).toContain('1.50');
		expect(target.querySelector('[data-testid="standing-held-back"]')?.textContent).toContain('Pass');

		// A finding's evidence link opens the tab that holds the proof.
		const evidenceButton = Array.from(target.querySelectorAll<HTMLButtonElement>('[data-testid="finding-thin"] button')).find((button) => button.textContent?.includes('Evidence'));
		evidenceButton?.click();
		await waitForCondition(() => target.querySelector('[data-testid="stress-matrix"]') !== null);
		expect(target.querySelector('[data-testid="strategy-tab-robustness"]')?.getAttribute('aria-pressed')).toBe('true');
		expect(target.querySelector('[data-testid="stress-row-walk_forward"]')?.textContent).toContain('83% OOS/IS Sharpe');
		expect(target.querySelector('[data-testid="stress-row-parameter_jitter"]')?.textContent).toContain('Pass · thin');
		expect(target.querySelector('[data-testid="jitter-slots"]')?.children.length).toBe(15);
		expect(target.querySelector('[data-testid="held-back-verdict"]')?.textContent).toContain('Pass');
	});

	it('shows the parameters that drive execution against their search space on Parameters', async () => {
		const params = { fast: 12, slow: 26, signal: 9, _asset: 'BTC', _parameter_space: { fast: [8, 12, 16], slow: [20, 26] } };
		apiMocks.getStrategyContainer.mockResolvedValue(buildContainer(['B1001'], { params }));
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="strategy-tab-parameters"]') !== null);
		clickByTestId(target, 'strategy-tab-parameters');
		await waitForCondition(() => target.querySelector('[data-testid="parameter-space-fast"]') !== null);

		expect(target.querySelector('[data-testid="parameter-space-fast"]')?.textContent).toContain('inside its range');
		expect(target.querySelector('[data-testid="parameter-space-slow"]')?.textContent).toContain('at the high edge of its range');
		expect(target.querySelector('[data-testid="parameter-space-signal"]')?.textContent).toContain('fixed (not searched)');
		expect(target.querySelector('[data-testid="parameters-contract"]')?.textContent).toContain('_asset');
		expect(target.querySelector('[data-testid="parameters-driver"]')?.textContent).toContain('No run is pinned');

		clickByTestId(target, 'parameters-edit');
		// The editor sits on the same tab, folded until Edit opens it.
		await waitForCondition(() => (target.querySelector('[data-testid="backtest-parameter-panel"]') as HTMLDetailsElement | null)?.open === true);
	});
	it('keeps the archived banner and revive action in the Summary gate card', async () => {
		const container = buildContainer(['B1001']);
		(container.strategy as Record<string, unknown>).state = 'archived';
		(container.events as Record<string, unknown>[]) = [
			{
				id: 'E1', strategy_id: 'S0001', from_state: 'quick_screen', to_state: 'gauntlet', actor: 'system',
				reason: null, idempotency_key: null, created_at: '2026-03-02T00:00:00Z', owner_from: null, owner_to: null, details_json: null,
			},
			{
				id: 'E2', strategy_id: 'S0001', from_state: 'gauntlet', to_state: 'archived', actor: 'gauntlet_sweep',
				reason: 'Failed the gauntlet', idempotency_key: null, created_at: '2026-03-05T00:00:00Z', owner_from: null, owner_to: null, details_json: null,
			},
		];
		apiMocks.getStrategyContainer.mockResolvedValue(container);
		apiMocks.getResult.mockImplementation(async (resultId: string) => buildResult(resultId));

		app = mount(StrategyDetailPage, { target });
		await waitForCondition(() => target.querySelector('[data-testid="overview-revive-button"]') !== null);

		const gate = target.querySelector('[data-testid="gate-card"]');
		expect(gate?.contains(target.querySelector('[data-testid="overview-revive-button"]'))).toBe(true);
		expect(gate?.textContent).toContain('Strategy archived');
		expect(target.querySelector('[data-testid="rail-gate"]')?.textContent).toContain('Strategy archived');
		expect(target.querySelector('[data-testid="rail-stage-quick_screen"]')?.getAttribute('data-state')).toBe('done');
		expect(target.querySelector('[data-testid="rail-stage-gauntlet"]')?.getAttribute('data-state')).toBe('stopped');
		expect(target.querySelector('[data-testid="rail-stage-gauntlet"]')?.textContent).toContain('Archived here');
		// No promotion checklist for a strategy outside the pipeline.
		expect(target.querySelector('[data-testid^="readiness-"]')).toBeNull();
	});
});
