/**
 * Forven agent client (TypeScript) — a first-class typed client so the in-app
 * (Tauri) AI assistant or any browser/Node agent can drive the full Forven
 * strategy lifecycle over the same REST API the rest of the UI uses.
 *
 * This is the TS sibling of `forven/agent/client.py`. It reuses `fetchApi`
 * from ./core (auth headers + base discovery + fallback) so it works in the
 * Tauri desktop app, the browser, and tests with no extra config.
 *
 * MCP is not involved: the MCP server is just a stdio wrapper over this same
 * API. This client covers the research workflow and reads current gate decisions.
 */

import { fetchApi } from './core';
import { getAiDropzoneSession, listAiDropzoneSessions, getRobustnessResult } from './backtesting';
import { getStrategyReadiness, checkReadiness, type ReadinessQuery } from './dataReadiness';
import { getProbationStatus, getProbationOverview } from './probation';
import type { PaperRevalidation } from './paper';
import type {
	PipelineExplainBlocker, PipelineActivity, PipelineComparison, PipelineDataReadiness, PipelineExplainAction,
	PipelineExplainEvidence, PipelineExplainStrategy,
} from './lifecycle';

export const STAGE_QUICK_SCREEN = 'quick_screen';
export const STAGE_GAUNTLET = 'gauntlet';
export const STAGE_PAPER = 'paper';

export interface SideMetrics {
	profit_factor: number | null;
	sharpe: number | null;
	total_trades: number | null;
	max_drawdown_pct: number | null;
	win_rate: number | null;
	total_return_pct: number | null;
}

export interface CompactBacktest {
	ok?: boolean;
	error?: string;
	reason_code?: string;
	retryable?: boolean;
	next_actions?: string[];
	result_id?: string;
	asset?: string;
	trade_mode?: string;
	in_sample: SideMetrics;
	out_of_sample: SideMetrics;
}

interface AgentGateBlocker {
	id: string;
	reason_code: string;
	message: string;
	kind: string;
	source: string;
	actionable: string | null;
	action: string | null;
	validation_steps: string[];
	validation_reruns?: PipelineExplainBlocker['validation_reruns'];
	retryable?: boolean;
	severity: 'hold' | 'block';
}

interface GateFeedback {
	gate_reason_code?: string | null;
	manual_action_required?: boolean;
	execution?: {
		kind: string;
		engine_version: number;
		accepted_engine_version: number | null;
		paper_revalidation: PaperRevalidation | null;
		next_action: PipelineExplainAction | null;
	} | null;
	testing_notice?: string;
	profitability_deferred?: boolean;
}

export type AgentGateReport = {
	strategy_id: string;
	next_actions: string[];
} & (GateFeedback & {
	ok: true;
	lifecycle_status?: string | null;
	workflow?: PipelineExplainStrategy['workflow'];
	generated_at: string;
	stage: string;
	pipeline_stage: string;
	target_stage: string | null;
	status: string;
	strategy: Pick<PipelineExplainStrategy, 'id' | 'display_id' | 'name' | 'type' | 'symbol' | 'timeframe' | 'stage'>;
	promotion_ready: boolean | null;
	agent_may_promote: boolean;
	gate_reason: string | null;
	untestable_code: string | null;
	blockers: AgentGateBlocker[];
	failed_gates: AgentGateBlocker[];
	latest_gate_failure: AgentGateBlocker | null;
	comparisons: PipelineComparison[];
	next_action: PipelineExplainAction | null;
	pending_approval: PipelineExplainStrategy['pending_approval'];
	last_rejection: PipelineExplainStrategy['last_rejection'];
	gauntlet: PipelineExplainStrategy['gauntlet'];
	readiness: { ready: boolean | null; steps: PipelineExplainStrategy['readiness_steps']; strategy_id: string };
	evidence: PipelineExplainEvidence;
	data_readiness: PipelineDataReadiness | null;
	latest_result: { result_id: string; created_at: string | null } | null;
} | {
	ok: false;
	error: string;
	detail?: string;
	promotion_ready: null;
	agent_may_promote: false;
});

export interface StrategyStatus extends GateFeedback {
	id: string;
	pipeline_stage?: string;
	blockers?: AgentGateBlocker[];
	next_action?: PipelineExplainAction | null;
	untestable_code?: string | null;
	wait_outcome?: 'timed_out' | 'error' | 'manual_action_required' | 'paper' | 'live' | 'decision';
	gate_status?: string | null;
	gate_reason?: string | null;
	workflow?: PipelineExplainStrategy['workflow'];
	next_actions?: string[];
	timed_out?: true;
	error?: string;
	stage: string | null;
	status: string | null;
}

export interface QuickScreenResult {
	pass: boolean | null;
	reasons: string[];
}

export interface EnqueueVerdict {
	file: string;
	dataset_id: string;
	strategy_id?: string | null;
	lookahead_blocked?: boolean | null;
	metrics?: CompactBacktest;
	quick_screen?: QuickScreenResult;
	promotion?: unknown;
	gate_report?: AgentGateReport;
	status?: string;
	workflow_id?: string | null;
	message?: string;
	enqueued: boolean;
	error?: string;
}

/**
 * Optional offline estimates shared with the Python helper. Active presets and
 * full-precision measurements come from getGateReport on the server.
 */
export const QUICK_SCREEN_THRESHOLDS = {
	min_profit_factor: 1.0,
	min_sharpe: 0.0,
	max_sharpe: 5.0,
	max_drawdown_pct: 0.3,
	min_trades: 20,
	min_oos_sharpe: -0.5,
	min_total_return_pct: 0.0,
};

export interface RunBacktestOpts {
	tradeMode?: string;
	parameters?: Record<string, unknown>;
	timeframe?: string;
	start?: string;
	end?: string;
	leverage?: number;
	sessionId?: string;
	compact?: boolean;
}

function post<T>(endpoint: string, body: unknown, timeoutMs = 300_000): Promise<T> {
	return fetchApi<T>(endpoint, { method: 'POST', body: JSON.stringify(body ?? {}), timeoutMs });
}
function get<T>(endpoint: string, timeoutMs = 60_000): Promise<T> {
	return fetchApi<T>(endpoint, { method: 'GET', timeoutMs });
}

function objectId(value: string): string {
	const id = value.trim();
	if (!id || id === '.' || id === '..' || /[\\/]/.test(id) || [...id].some((c) => c.charCodeAt(0) < 32)) {
		throw new Error('Supply a single ID from the corresponding Forven list, without a path.');
	}
	return id;
}

export const ForvenAgent = {
	// ── read ─────────────────────────────────────────────────────────
	health: () => get<Record<string, unknown>>('/health', 15_000),
	getContext: () => get<Record<string, unknown>>('/ai-dropzone/context'),
	getQuantSkills: (regime?: string) =>
		get<unknown>(`/quant-skills${regime ? `?regime=${encodeURIComponent(regime)}` : ''}`),
	listSessions: listAiDropzoneSessions,
	getSession: (id: string) => getAiDropzoneSession(objectId(id)),
	getRobustnessResult: (id: string) => getRobustnessResult(objectId(id)),
	getProbation: (id?: string) => id === undefined ? getProbationOverview() : getProbationStatus(objectId(id)),
	getDataReadiness: (input: string | ReadinessQuery) =>
		typeof input === 'string' ? getStrategyReadiness(objectId(input)) : checkReadiness(input),
	listStrategies: (status?: string) =>
		get<unknown>(`/strategies${status ? `?status=${encodeURIComponent(status)}` : ''}`),
	getStrategy: (id: string) => get<Record<string, unknown>>(`/strategies/${encodeURIComponent(objectId(id))}/container`),
	getRecentRuns: (limit = 20) => get<unknown>(`/backtesting/runs?limit=${limit}`),
	getResult: (id: string) => get<unknown>(`/results/${encodeURIComponent(objectId(id))}`),

	async getStatus(id: string, timeoutMs?: number): Promise<StrategyStatus> {
		const sid = id.trim();
		try {
			const report = await this.getGateReport(sid, timeoutMs);
			if (!report.ok) {
				return { id: sid, stage: null, status: null, error: report.error, next_actions: report.next_actions };
			}
			return {
				id: sid, stage: report.stage, status: report.lifecycle_status || report.stage,
				gate_status: report.status, gate_reason: report.gate_reason, workflow: report.workflow,
				gate_reason_code: report.gate_reason_code, manual_action_required: report.manual_action_required,
				pipeline_stage: report.pipeline_stage, blockers: report.blockers, execution: report.execution,
				next_action: report.next_action, next_actions: report.next_actions, untestable_code: report.untestable_code,
				profitability_deferred: report.profitability_deferred, testing_notice: report.testing_notice,
			};
		} catch (error) {
			// Older backends have only the lifecycle container. Never hide an outage or auth error.
			if (![404, 405].includes(Number((error as { status?: number })?.status))) throw error;
			type StageRow = Partial<StrategyStatus>;
			const c = await get<StageRow & { configuration?: StageRow; strategy?: StageRow }>(
				`/strategies/${encodeURIComponent(objectId(sid))}/container?result_limit=1&trade_limit=1`, timeoutMs,
			);
			const stage = c?.configuration?.stage || c?.strategy?.stage || c?.stage || null;
			const status = c?.configuration?.status || c?.strategy?.status || c?.status || null;
			return { id: sid, stage, status };
		}
	},

	getPipelineActivity: () => get<PipelineActivity>('/lifecycle/pipeline/activity'),

	async getGateReport(id: string, timeoutMs?: number): Promise<AgentGateReport> {
		const sid = id.trim();
		if (!sid) throw new Error('A strategy ID is required.');
		const report = await get<AgentGateReport>(`/lifecycle/strategies/${encodeURIComponent(objectId(sid))}/gate-report`, timeoutMs);
		if (report?.strategy_id !== sid || typeof report.ok !== 'boolean' || typeof report.agent_may_promote !== 'boolean') {
			throw new Error('The gate report did not match the requested strategy. Refresh Forven and retry.');
		}
		return report;
	},

	// ── write / lifecycle ────────────────────────────────────────────
	createSession: (label = '', actor = 'in-app-agent', objective = '') =>
		post<{ id: string }>('/ai-dropzone/sessions', { label, actor, objective }),
	closeSession: (id: string) => post<unknown>(`/ai-dropzone/sessions/${encodeURIComponent(objectId(id))}/close`, {}),
	registerFile: (filePath: string, sessionId?: string) =>
		post<Record<string, unknown>>('/strategies/intake/register-file',
			{ file_path: filePath, source: 'in_app_agent', ...(sessionId ? { session_id: sessionId } : {}) }),

	async runBacktest(strategyId: string, datasetId: string, opts: RunBacktestOpts = {}) {
		const body: Record<string, unknown> = {
			strategy_id: strategyId, dataset_id: datasetId, request_source: 'in_app_agent',
		};
		if (opts.tradeMode) body.trade_mode = opts.tradeMode;
		if (opts.parameters) body.parameters = opts.parameters;
		if (opts.timeframe) body.timeframe = opts.timeframe;
		if (opts.start) body.start = opts.start;
		if (opts.end) body.end = opts.end;
		if (opts.leverage != null) body.leverage = opts.leverage;
		if (opts.sessionId) body.session_id = opts.sessionId;
		const res = await post<Record<string, unknown>>('/backtesting/run', body);
		return opts.compact ? ForvenAgent.compactResult(res) : res;
	},
	runOptimization: (strategyId: string, datasetId: string, opts: { nTrials?: number; objective?: string; parameterRanges?: Record<string, unknown> } = {}) =>
		post('/backtesting/optimize', {
			strategy_id: strategyId, dataset_id: datasetId,
			...(opts.nTrials != null ? { n_trials: opts.nTrials } : {}),
			...(opts.objective ? { objective: opts.objective } : {}),
			...(opts.parameterRanges ? { parameter_ranges: opts.parameterRanges } : {}),
		}),
	runVerdict: (strategyId: string, datasetId: string, tests?: string[]) =>
		post('/backtesting/verdict/run', { strategy_id: strategyId, dataset_id: datasetId, ...(tests ? { tests } : {}) }),
	async promote(strategyId: string, toStatus: string, opts: { fromStatus?: string; reason?: string; force?: boolean } = {}) {
		if (opts.force) throw new Error('Agent promotions must pass the active gates. Read the gate report first.');
		const target = toStatus.trim().toLowerCase();
		if (!['quick_screen', 'gauntlet', 'paper', 'archived', 'rejected'].includes(target)) {
			throw new Error('Choose a non-live stage. Use the operator controls for live probation or graduation.');
		}
		return post<Record<string, unknown>>(`/strategies/${encodeURIComponent(objectId(strategyId))}/promote`, {
			to_status: target, reason: opts.reason ?? 'in_app_agent', force: false, agent_request: true,
			...(opts.fromStatus ? { from_status: opts.fromStatus } : {}),
		});
	},

	// ── helpers (mirror the Python client) ───────────────────────────
	compactResult(result: Record<string, any>): CompactBacktest {
		const m = (result?.metrics && typeof result.metrics === 'object') ? result.metrics : result;
		const keys: (keyof SideMetrics)[] = ['profit_factor', 'sharpe', 'total_trades', 'max_drawdown_pct', 'win_rate', 'total_return_pct'];
		const side = (name: string): SideMetrics => {
			const s = (m?.[name] && typeof m[name] === 'object') ? m[name] : {};
			return Object.fromEntries(keys.map((k) => [k, s[k] ?? null])) as unknown as SideMetrics;
		};
		const error = !result || typeof result !== 'object' || Array.isArray(result)
			? 'Missing backtest response. Check Diagnostics and existing runs.'
			: result.error || (result.ok === false ? result.detail || 'Backtest failed. Check Diagnostics.' : null);
		return {
			result_id: result?.result_id, asset: result?.asset, trade_mode: result?.trade_mode,
			in_sample: side('in_sample'), out_of_sample: side('out_of_sample'),
			...(error ? {
				ok: false, error: String(error), reason_code: result?.reason_code,
				retryable: result?.retryable, next_actions: result?.next_actions,
			} : {}),
		};
	},

	quickScreen(c: CompactBacktest, thresholds = QUICK_SCREEN_THRESHOLDS): QuickScreenResult {
		if (c?.error) return { pass: null, reasons: [c.error] };
		const t = { ...QUICK_SCREEN_THRESHOLDS, ...thresholds };
		const reasons: string[] = [];
		const num = (x: unknown) => (typeof x === 'number' ? x : null);
		const sides = (['in_sample', 'out_of_sample'] as const).map((side) => ((c as any)?.[side] ?? {}) as Record<string, unknown>);
		const trades = sides.map((s) => num(s.total_trades) ?? 0);
		const total = trades[0] + trades[1];
		// Trade-weighted whole-window ratio (the gate itself sums gross profit and loss).
		const weighted = (key: string): number | null => {
			let sum = 0;
			let weight = 0;
			sides.forEach((s, i) => {
				const v = num(s[key]);
				if (v !== null && trades[i] > 0) {
					sum += v * trades[i];
					weight += trades[i];
				}
			});
			return weight > 0 ? sum / weight : null;
		};
		const pf = weighted('profit_factor');
		const sh = weighted('sharpe');
		const returns = sides.map((s) => num(s.total_return_pct));
		const ret = returns.some((r) => r !== null) ? returns.reduce<number>((acc, r) => acc * (1 + (r ?? 0)), 1) - 1 : null;
		const drawdowns = sides.map((s) => num(s.max_drawdown_pct)).filter((d): d is number => d !== null);
		const dd = drawdowns.length ? Math.max(...drawdowns) : null;
		if (total < t.min_trades) reasons.push(`whole-window total_trades ${total} < ${t.min_trades} (the gauntlet widens the window before judging)`);
		if (pf === null || pf < t.min_profit_factor) reasons.push(`whole-window profit_factor ${pf} < ${t.min_profit_factor}`);
		if (sh === null || sh <= t.min_sharpe) reasons.push(`whole-window sharpe ${sh} not above ${t.min_sharpe}`);
		if (dd === null || dd >= t.max_drawdown_pct) reasons.push(`max_drawdown_pct ${dd} >= ${t.max_drawdown_pct}`);
		if (ret === null || ret < t.min_total_return_pct) reasons.push(`whole-window total_return_pct ${ret} < ${t.min_total_return_pct}`);
		(['in_sample', 'out_of_sample'] as const).forEach((side, i) => {
			const v = num(sides[i].sharpe);
			if (v !== null && v > t.max_sharpe) reasons.push(`${side} sharpe ${v} > ${t.max_sharpe} (implausible: check for a leak)`);
		});
		const oosSharpe = num(sides[1].sharpe);
		if (oosSharpe !== null && trades[1] > 0 && oosSharpe <= t.min_oos_sharpe) reasons.push(`out_of_sample sharpe ${oosSharpe} not above ${t.min_oos_sharpe}`);
		return { pass: reasons.length === 0, reasons };
	},

	/** Queue a canonical screen. The workflow owns admission and all later checks. */
	async enqueueCandidate(filePath: string, datasetId: string, opts: { sessionId?: string; tradeMode?: string; parameters?: Record<string, unknown> } = {}): Promise<EnqueueVerdict> {
		const verdict: EnqueueVerdict = { file: filePath, dataset_id: datasetId, enqueued: false };
		const reg = await this.registerFile(filePath, opts.sessionId);
		const sid = typeof reg?.strategy_id === 'string' ? reg.strategy_id : null;
		verdict.strategy_id = sid;
		verdict.lookahead_blocked = typeof reg?.lookahead_blocked === 'boolean' ? reg.lookahead_blocked : null;
		if (!sid) return { ...verdict, error: String(reg?.error || 'Registration returned no strategy ID. Check the file and retry.') };
		if (reg.lookahead_blocked || reg.untestable_reason || reg.stage === 'archived' || reg.stage === 'rejected') {
			return { ...verdict, error: String(reg.untestable_reason || 'Registration blocked. Review the gate report.') };
		}
		const response = await post<EnqueueVerdict>(`/lifecycle/strategies/${encodeURIComponent(objectId(sid))}/enqueue`, {
			dataset_id: datasetId, trade_mode: opts.tradeMode, parameters: opts.parameters, session_id: opts.sessionId,
		});
		if (response?.strategy_id !== sid || typeof response.enqueued !== 'boolean') {
			return { ...verdict, error: 'Unexpected queue response. Read the gate report before submitting again.' };
		}
		return { ...verdict, ...response };
	},

	/** Poll until paper, a terminal result or an explicit manual hold. */
	async waitForPaper(strategyIds: string[], opts: { timeoutMs?: number; intervalMs?: number } = {}): Promise<Record<string, StrategyStatus>> {
		const timeout = opts.timeoutMs ?? 3_600_000;
		const interval = opts.intervalMs ?? 90_000;
		if (!Number.isFinite(timeout) || timeout < 0 || !Number.isFinite(interval) || interval <= 0) {
			throw new Error('Use a positive polling interval and a non-negative timeout.');
		}
		const deadline = Date.now() + timeout;
		const pending = new Set(strategyIds.map((id) => id.trim()).filter(Boolean));
		if (!pending.size) throw new Error('Pass at least one strategy ID.');
		const stopped = new Set(['blocked_merit', 'awaiting_operator', 'untestable', 'reference']);
		const paper = new Set(['paper', 'paper_trading']);
		const live = new Set(['probation', 'live_graduated', 'deployed', 'live']);
		const terminal = new Set([...paper, ...live, 'archived', 'rejected', 'failed', 'backtest_failed']);
		const snap: Record<string, StrategyStatus> = Object.create(null);
		while (pending.size && Date.now() < deadline) {
			for (const id of pending) {
				const budget = deadline - Date.now();
				if (budget <= 0) break;
				try {
					const row = await this.getStatus(id, Math.min(60_000, budget));
					if (row.error && row.error !== 'strategy_not_found' && !row.stage && snap[id]) {
						row.stage = snap[id].stage;
						row.status = snap[id].status;
					}
					snap[id] = row;
					if (row.manual_action_required === true || terminal.has((row.stage || row.status || '').trim().toLowerCase())
						|| stopped.has(row.gate_status || '') || row.error === 'strategy_not_found') pending.delete(id);
				} catch (error) {
					const failure = error as { status?: number; payload?: { detail?: unknown } };
					const status = Number(failure?.status);
					const detail = failure?.payload?.detail;
					if (status === 503 && typeof detail === 'string' && /^(api|operator) key not configured$/i.test(detail.trim())) throw error;
					if (status >= 400 && status < 500 && ![408, 429].includes(status)) throw error;
					snap[id] = {
						id, stage: snap[id]?.stage ?? null, status: snap[id]?.status ?? null,
						error: 'Gate check unavailable. Check the API in Diagnostics.',
					};
				}
			}
			if (pending.size) await new Promise((r) => setTimeout(r, Math.max(0, Math.min(interval, deadline - Date.now()))));
		}
		for (const id of pending) {
			const row = snap[id] ?? { id, stage: null, status: null };
			snap[id] = {
				...row, timed_out: true,
				next_actions: row.next_actions?.length ? row.next_actions : ['Check the gate report before retrying the wait.'],
			};
		}
		for (const row of Object.values(snap)) {
			const stage = (row.stage || row.status || '').trim().toLowerCase();
			if (row.timed_out) row.wait_outcome = 'timed_out';
			else if (row.error) row.wait_outcome = 'error';
			else if (row.manual_action_required === true || row.gate_status === 'awaiting_operator') row.wait_outcome = 'manual_action_required';
			else if (paper.has(stage)) row.wait_outcome = 'paper';
			else if (live.has(stage)) row.wait_outcome = 'live';
			else row.wait_outcome = 'decision';
		}
		return snap;
	},
};

export default ForvenAgent;
