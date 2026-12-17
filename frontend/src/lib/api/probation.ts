// Live probation: a strategy trading live at reduced size until its live
// trades confirm the backtest (forven/probation.py). Every automatic move has a
// manual twin here.
import { ApiError, fetchApi } from './core';
import { probationPermissions } from '$lib/utils/probation';

export const PROBATION_CONFIRM_PHRASE = 'PROBATION';
export const GO_LIVE_CONFIRM_PHRASE = 'GO LIVE';

export type ProbationState = 'active' | 'paused' | 'demoting' | 'graduated' | 'demoted';

export interface ProbationCheck {
	key: string;
	label: string;
	ok: boolean | null;
	detail: string;
	/** Canonical test names measured against the confirmation used for admission. */
	passed_tests?: string[];
	/** Historical responses included this flag. All current checks are mandatory. */
	bypassable?: boolean;
	code?: string | null;
	current?: number | null;
	required?: number | null;
	unavailable_reason?: string | null;
}

export interface ProbationTrigger {
	key: string;
	label: string;
	detail: string;
}

export interface ProbationLadder {
	start_size_pct: number;
	step_trades: number;
	step_size_pct: number;
	graduate_trades: number;
}

export interface ProbationNextStep {
	at_trades: number;
	size_pct: number;
}

export interface ProbationAutomation {
	auto_entry: boolean;
	auto_graduate: boolean;
	auto_demote: boolean;
}

export interface ProbationHistoryEvent {
	event: string;
	at?: string;
	actor?: string;
	[key: string]: unknown;
}

export interface ProbationRecord {
	strategy_id: string;
	state: ProbationState;
	size_pct: number;
	size_locked: boolean;
	entered_at: string | null;
	entered_by: string | null;
	bypassed: string[];
	history: ProbationHistoryEvent[];
	demotion_count: number;
	last_demoted_at: string | null;
	status_reason: string | null;
	in_probation: boolean;
}

export interface ProbationLiveRecord {
	evidence_version?: string;
	prior_live_trades?: number;
	probation_return_pct?: number | null;
	probation_net_usd?: number | null;
	cost_reviews_pending?: number;
	cost_reviews_verified?: number;
	live_trades: number;
	live_return_pct: number | null;
	live_net_usd?: number | null;
	closed_trades?: number | null;
	unresolved_trades?: number | null;
	live_drawdown_pct: number;
	drawdown_limit_pct: number | null;
	losing_streak: number;
	losing_streak_limit: number | null;
	backtest_trades: number;
	sequential_state: string | null;
	mismatched_trades: number;
	triggers: ProbationTrigger[];
}

export interface MarketVolumeEvidence {
	current: number | null;
	required: number | null;
}

export interface ProbationEntryReport {
	strategy_id?: string;
	coin_volume?: MarketVolumeEvidence | null;
	home_coin?: string;
	paper_return_pct?: number | null;
	unresolved_trades?: number;
	eligible: boolean;
	checks: ProbationCheck[];
	failing: ProbationCheck[];
	slow: boolean;
	trades_per_month: number | null;
	paper_days: number | null;
	confirmation: { matched: number; mismatched: number; closed: number };
	/** Matched paper trades (and, for slow strategies, paper days) probation needs. */
	need_trades?: number;
	need_days?: number;
	notes: string[];
}

export interface ProbationSkip {
	at?: string;
	asset?: string;
	reason?: string;
}

export interface ProbationStatus {
	cost_review?: { verified: number; held: string[] };
	entry_block?: string | null;
	strategy_id: string;
	stage: string;
	record: ProbationRecord | null;
	in_probation: boolean;
	automation: ProbationAutomation;
	ladder: ProbationLadder;
	skips: ProbationSkip[];
	live?: ProbationLiveRecord;
	open_positions?: number;
	next_step?: ProbationNextStep | null;
	ladder_size_pct?: number;
	max_size_pct?: number;
	size_increase_block?: string | null;
	graduation?: { eligible: boolean; checks: ProbationCheck[]; failing: ProbationCheck[] };
	entry?: ProbationEntryReport;
}

export interface ProbationOverviewRow {
	strategy_id: string;
	display_id: string;
	name: string;
	symbol: string;
	timeframe: string;
	state: ProbationState;
	size_pct: number;
	size_locked: boolean;
	entered_at: string | null;
	live_trades: number;
	live_return_pct: number | null;
	closed_trades?: number | null;
	unresolved_trades?: number | null;
	triggers: ProbationTrigger[];
	next_step: ProbationNextStep | null;
	/** failed: demotion recommended; ready: waits for GO LIVE; step: earned the next size by hand;
	 * unmeasured: no backtest trades to compare with, so its loss limits are off. */
	verdict?: 'failed' | 'ready' | 'step' | 'unmeasured' | null;
	verdict_detail?: string | null;
}

export interface ProbationReadyRow {
	coin_volume?: MarketVolumeEvidence | null;
	home_coin?: string;
	need_trades?: number;
	need_days?: number;
	paper_return_pct?: number | null;
	strategy_id: string;
	display_id: string;
	name: string;
	symbol: string;
	timeframe: string;
	eligible: boolean;
	failing: (Omit<ProbationCheck, 'ok'> & { ok?: boolean | null })[];
	confirmation: { matched: number; mismatched: number; closed: number };
}

export interface ProbationOverview {
	strategies: ProbationOverviewRow[];
	ladder: ProbationLadder;
	max_strategies: number;
	automation: ProbationAutomation;
	ready: { checked_at: string | null; strategies: ProbationReadyRow[] };
}

export type ProbationBadges = Record<string, { state: ProbationState; size_pct: number }>;

/** The refusal the backend sends: a message plus the checks that failed. */
export interface ProbationRefusal {
	message: string;
	checks: ProbationCheck[];
	needs_confirm: string | null;
}

export function probationRefusal(error: unknown): ProbationRefusal | null {
	if (!(error instanceof ApiError)) return null;
	const detail = (error.payload as { detail?: unknown } | null)?.detail;
	if (detail && typeof detail === 'object') {
		const d = detail as Partial<ProbationRefusal>;
		return {
			message: String(d.message ?? error.message),
			checks: Array.isArray(d.checks) ? d.checks : [],
			needs_confirm: d.needs_confirm ?? null,
		};
	}
	return { message: error.message, checks: [], needs_confirm: null };
}

const post = <T>(path: string, body: unknown) =>
	fetchApi<T>(path, { method: 'POST', body: JSON.stringify(body) });

function strategyPath(id: string, action = '') {
	if (!id || id !== id.trim() || id === '.' || id === '..' || /[\\/]/.test(id) || [...id].some(c => c.charCodeAt(0) < 32)) {
		throw new Error('Select a valid strategy in the Lab and retry.');
	}
	return `/probation/strategies/${encodeURIComponent(id)}${action ? `/${action}` : ''}`;
}

export const getProbationOverview = () => fetchApi<ProbationOverview>('/probation');
export const getProbationBadges = () => fetchApi<ProbationBadges>('/probation/badges');
export const getProbationStatus = (id: string) => fetchApi<ProbationStatus>(strategyPath(id));

export const reviewProbationCosts = (id: string, evidenceVersion: string) =>
	fetchApi<ProbationStatus>(strategyPath(id, 'reconcile-costs'), {
		method: 'POST',
		body: JSON.stringify({ evidence_version: evidenceVersion }),
		// Both fill and funding histories may require multiple pages.
		timeoutMs: 120_000,
	});

/** Single starts use the displayed review. Bulk starts read each strategy before its own request.
 * The server independently repeats the gate before moving any real funds. */
export function startProbation(
	id: string, body: { confirm: string; reason?: string }, reviewed?: ProbationStatus,
): Promise<ProbationStatus> {
	const path = strategyPath(id, 'start');
	const submit = (status: ProbationStatus) => {
		if (status?.strategy_id !== id || (status.record && status.record.strategy_id !== id)) {
			throw new Error('The reply did not match this strategy. Refresh its checks.');
		}
		const { start, entry } = probationPermissions(status);
		if (!start) {
			throw new Error(status.entry_block || entry.warning || entry.failing[0]?.detail || 'Refresh probation checks before entry.');
		}
		return post<ProbationStatus>(path, { confirm: body.confirm, reason: body.reason });
	};
	return reviewed ? submit(reviewed) : getProbationStatus(id).then(submit);
}

/** null follows the ladder again; 100 graduates (needs GO LIVE). */
export const setProbationSize = (id: string, sizePct: number | null, confirm?: string) =>
	post<ProbationStatus>(strategyPath(id, 'size'), { size_pct: sizePct, confirm: confirm ?? null });

export const graduateProbation = (id: string, body: { confirm: string }) =>
	post<ProbationStatus>(strategyPath(id, 'graduate'), { confirm: body.confirm });

export const pauseProbation = (id: string, paused: boolean) =>
	post<ProbationStatus>(strategyPath(id, 'pause'), { paused });

export const demoteProbation = (id: string, reason = '') =>
	post<ProbationStatus>(strategyPath(id, 'demote'), { reason });

export const getProbationAutomation = () => fetchApi<ProbationAutomation>('/probation/automation');

export const setProbationAutomation = (changes: Partial<ProbationAutomation> & { confirm?: string | null }) =>
	post<ProbationAutomation>('/probation/automation', changes);

export const runProbationCheck = () => post<Record<string, unknown>>('/probation/check', {});
