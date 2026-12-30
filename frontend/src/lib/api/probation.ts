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
	/** Legacy ladder only. Pool sizing comes from the live allocation and trial. */
	size_pct: number | null;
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
	version?: string | null;
	trial_offer?: TrialFit | null;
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
	shared_pool_active?: boolean;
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
	first_live_trial?: FirstLiveTrial | null;
	normal_size_exception?: NormalSizeException | null;
	paper_policy?: PaperPolicy | null;
	r_metrics?: RCycleMetrics | null;
}

export interface PaperPolicy {
	preset: 'balanced' | 'faster' | 'stricter' | 'legacy' | 'custom';
	fast_pace_per_month: number;
	fast_trades: number;
	fast_days: number;
	regular_pace_per_month: number;
	regular_trades: number;
	regular_days: number;
	slow_trades: number;
	slow_days: number;
	first_live_cycles: number;
	trial_tiers_pct: number[];
	r_loss_holds_enabled: boolean;
	max_cumulative_r_loss: number;
	max_peak_drawdown_r: number;
	max_cost_overrun_streak: number;
	adverse_stop_slip_pct: number;
	enforce_adverse_stop_stress: boolean;
	version_id: string;
	saved_at?: string;
	actor?: string;
}

export interface PaperPolicyResponse {
	policy: PaperPolicy;
	presets: Record<string, PaperPolicy>;
	history: PaperPolicy[];
}

export interface PaperPolicyPreview {
	previewed_at: string;
	total_paper_strategies: number;
	current_policy: PaperPolicy;
	candidate_policy: PaperPolicy;
	current_qualifying_count: number;
	candidate_qualifying_count: number;
	delta: number;
	newly_qualified: Array<{ strategy_id: string; symbol: string; tier: string; closed_trades: number; monitored_days: number }>;
	newly_blocked: Array<{ strategy_id: string; symbol: string; tier: string; reason: string; closed_trades: number; monitored_days: number }>;
	candidate_block_reasons: Record<string, number>;
}

export interface PaperEvidenceAudit {
	audited_at: string;
	counts: {
		total_paper: number;
		paper_only_reference: number;
		engine_mismatch: number;
		stale_validation: number;
		current_ready: number;
		with_qualifying_paper_trades: number;
	};
	examples: Record<string, Array<{ strategy_id: string; symbol: string; timeframe: string; paper_days: number; closed_paper_trades: number; reason: string | null }>>;
}

export interface FirstLiveTrial {
	strategy_id: string;
	state: 'pending_trial' | 'awaiting_normal_exception' | 'verified';
	tier_pct: number;
	required_cycles: number;
	completed_cycles: number;
	entered_at: string;
	verified_at: string | null;
	normal_exception_id: string | null;
	policy_version: string;
}

export interface NormalSizeException {
	exception_id: string;
	strategy_id: string;
	account_scope: string;
	strategy_version: string;
	policy_version: string;
	max_loss_usd: number;
	granted_at: string;
	expires_at: string;
	revoked_at: string | null;
	consumed_at: string | null;
}

export interface RCycleMetrics {
	cycles: number;
	cumulative_r: number;
	peak_r: number;
	max_drawdown_r: number;
	cost_overrun_streak: number;
	holds_enforced: boolean;
	holds: string[];
	warnings: string[];
	missing_denominator: boolean;
}

export interface ProbationOverviewRow {
	strategy_id: string;
	display_id: string;
	name: string;
	symbol: string;
	timeframe: string;
	state: ProbationState;
	/** Legacy ladder only. Pool sizing comes from the live allocation and trial. */
	size_pct: number | null;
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
	shared_pool_active?: boolean;
	strategies: ProbationOverviewRow[];
	ladder: ProbationLadder;
	max_strategies: number;
	automation: ProbationAutomation;
	ready: { checked_at: string | null; strategies: ProbationReadyRow[] };
}

export type ProbationBadges = Record<string, { state: ProbationState; size_pct: number | null }>;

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

export const getPaperPolicy = () => fetchApi<PaperPolicyResponse>('/probation/paper-policy');
export const previewPaperPolicy = (patch: Partial<PaperPolicy>) =>
	post<PaperPolicyPreview>('/probation/paper-policy/preview', patch);
export const savePaperPolicy = (patch: Partial<PaperPolicy>) =>
	post<{ policy: PaperPolicy; history: PaperPolicy[] }>('/probation/paper-policy', patch);
export const rollbackPaperPolicy = (versionId: string) =>
	post<{ policy: PaperPolicy; history: PaperPolicy[] }>('/probation/paper-policy/rollback', { version_id: versionId });
export const getPaperEvidenceAudit = () => fetchApi<PaperEvidenceAudit>('/probation/evidence-audit');
export interface TrialFit {
    terms: string;
    policy_version: string;
    exception_id?: string;
    strategy_id: string;
    asset: string;
    side: string;
    fit: 'trial_fits' | 'normal_only' | 'neither_fits';
    recommended_tier_pct: number | null;
    account_scope: string;
    strategy_version: string;
    normal_notional_usd: number;
    sizing_basis_usd: number;
    equity_usd: number;
    normal_stress_risk_usd: number;
    active_exception?: NormalSizeException | null;
    reason?: string | null;
}
export const getTrialFit = (id: string) => fetchApi<TrialFit>(strategyPath(id, 'trial-fit'));
export const grantNormalSizeException = (
	id: string,
	body: { terms: string; account_scope: string; strategy_version: string; max_loss_usd: number; ttl_hours?: number; confirm: string }
) => post<{ exception: NormalSizeException; trial: FirstLiveTrial | null }>(strategyPath(id, 'normal-size-exception'), body);
export const revokeNormalSizeException = (id: string) =>
	fetchApi<{ revoked: NormalSizeException | null; trial: FirstLiveTrial | null }>(strategyPath(id, 'normal-size-exception'), {
		method: 'DELETE',
	});

export const reviewProbationCosts = (id: string, evidenceVersion: string) =>
	fetchApi<ProbationStatus>(strategyPath(id, 'reconcile-costs'), {
		method: 'POST',
		body: JSON.stringify({ evidence_version: evidenceVersion }),
		// Both fill and funding histories may require multiple pages.
		timeoutMs: 120_000,
	});

export async function reviewTrial(id: string, status: ProbationStatus) {
	const fit = await getTrialFit(id);
	if (fit?.strategy_id !== id || !fit.terms || !fit.account_scope || !fit.strategy_version) {
		throw new Error('Refresh the offer for this strategy.');
	}
	// Explicit sizing can populate the metadata cache. Ask the server to
	// repeat the full gate before letting a cold-cache hold become ready.
	if (status.entry?.failing?.some(check => check.code === 'market_lot_unavailable')) {
		status = await getProbationStatus(id);
	}
	if (status.strategy_id !== id || !status.shared_pool_active ||
		(status.entry?.strategy_id !== undefined && status.entry.strategy_id !== id) ||
		(status.entry?.trial_offer && status.entry.trial_offer.terms !== fit.terms)) {
		throw new Error('The trial offer changed. Refresh sizing and review the new terms.');
	}
	return { status, fit };
}

export function reviewedTrialReady(status: ProbationStatus | null, fit?: TrialFit | null): boolean {
	if (!status?.shared_pool_active) return !fit;
	if (!status.entry?.version || !fit?.terms || !fit.account_scope || !fit.strategy_version ||
		fit.strategy_id !== status.strategy_id ||
		(status.entry.trial_offer && status.entry.trial_offer.terms !== fit.terms)) return false;
	const tier = fit.recommended_tier_pct;
	if (fit.fit === 'trial_fits') return typeof tier === 'number' && tier > 0 && tier < 100;
	const exception = fit.active_exception;
	return fit.fit === 'normal_only' && tier === 100 && Boolean(exception &&
		exception.exception_id === fit.exception_id && exception.strategy_id === fit.strategy_id &&
		exception.strategy_version === fit.strategy_version && exception.account_scope === fit.account_scope &&
		exception.policy_version === fit.policy_version && exception.max_loss_usd === fit.normal_stress_risk_usd &&
		!exception.consumed_at && !exception.revoked_at && Date.parse(exception.expires_at) > Date.now());
}

/** Shared-pool starts use only the offer shown before the operator typed the phrase.
 * The server independently repeats the gate before granting permission. */
export function startProbation(
	id: string, body: { confirm: string; reason?: string }, reviewed?: ProbationStatus,
	fit?: TrialFit | null,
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
		if (!reviewedTrialReady(status, fit) || (status.shared_pool_active && !reviewed)) {
			throw new Error('Refresh the trial offer and confirm the displayed terms.');
		}
		return post<ProbationStatus>(path, {
			confirm: body.confirm, reason: body.reason,
			...(fit ? { terms: fit.terms, evidence_version: status.entry?.version } : {}),
		});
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
