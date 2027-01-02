import { DEFAULT_TIMEOUT_MS, fetchApi, LONG_TIMEOUT_MS } from './core';
import { resourceId } from './researchMissions';

export type ResearchMode = 'directed' | 'assisted' | 'autonomous' | 'stopped';
export type ResearchScope = 'paper_gap' | 'synthetic' | 'queue_replay' | 'btc_overlap' | 'btc_range_gap';

export interface ResearchGrant {
	expires_at: string;
	scopes: Array<ResearchScope | 'research'>;
	max_experiments: number;
	concurrency: number;
	daily_tokens: number;
	weekly_tokens: number;
	daily_microusd: number;
	weekly_microusd: number;
	planning_daily_microusd: number;
	allowed_models: string[];
	destinations: Array<'local' | 'remote'>;
}

export interface ResearchPolicy {
	coordinator?: 'runtime' | 'foreground';
	version: number;
	mode: ResearchMode;
	effective_mode: ResearchMode;
	grant: ResearchGrant | null;
	starts_at: string | null;
	revoked_at: string | null;
	reason: string | null;
	system_mode: string;
	system_hold: string | null;
	used_experiments: number;
	active_experiments: number;
	legacy: { owner: 'legacy' | 'missions'; enabled: boolean | null };
}

export interface WorkerCandidate {
	agent_id: string;
	identity: string | null;
	enabled: boolean;
	bindable: boolean;
	bound: boolean;
	eligible: boolean;
	reason: string | null;
	preference: number;
	binding_version: number;
	configuration_digest: string;
}

export interface WorkerSelection {
	operation: 'comparison' | 'research';
	version: number;
	selected: string | null;
	reason: string | null;
	candidates: WorkerCandidate[];
}

export interface PaperAlternatives {
	windows: { start: string; end: string; id: string }[];
	options: {
		remove: string[];
		deltas: number[];
		minimum_without_one_day: number;
		lost_coverage: string[];
		drawdown_change_max: number;
		review: boolean;
	}[];
	assumptions: string;
	conclusion: string;
	limit: string;
}

export interface ResearchDecision {
	parent_mission_id?: string;
	alternatives?: PaperAlternatives | null;
	id: string;
	scope: ResearchScope;
	source_id: string;
	source_version: number;
	source_at: string;
	evidence_digest: string;
	mode: 'assisted' | 'autonomous';
	policy_version: number;
	created_at: string;
	expires_at: string;
	brain_id: number;
	version: number;
	state: 'pending' | 'accepted' | 'rejected' | 'expired' | 'dispatched' | 'held' | 'completed' | 'stopped';
	reason: string;
	changed_at: string;
	mission_id: string | null;
	task_display_id: string | null;
	actionable: boolean;
	declinable: boolean;
	receipt_hold?: boolean;
	outcome: string | null;
	plan: {
		title: string;
		question: string;
		control: string;
		reason: string;
		alternative: string;
		stop: string;
		worker: Pick<WorkerCandidate, 'agent_id' | 'identity' | 'configuration_digest' | 'binding_version'>;
		max_tokens: number;
		max_microusd: number;
	};
}

export interface ResearchCandidate {
	digest: string;
	title: string;
	mechanism: string;
	control: string;
	disproof: string;
	cutoff: string;
	experiment_id: string;
	parent_mission_id: string;
	evidence_ids: string[];
	proposed_trades: number;
	control_trades: number;
	gain_pp: number;
	stressed_gain_pp: number | null;
	can_submit: boolean;
	hold: string | null;
	task_id: number | null;
}

export interface DecisionDetail extends ResearchDecision {
	candidate?: ResearchCandidate | null;
	setting_diff?: {
		setting: string; baseline: number; variant: number; current: number | null;
		stale: boolean; reason?: string | null; rollback: string; uncertainty: string;
	} | null;
	history: { version: number; state: string; reason: string; created_at: string }[];
	assignment: { identity: string; agent_id: string; assigned_at: string; ended_at: string | null;
		alternatives: { agent_id: string; eligible: boolean; reason: string | null }[] } | null;
	usage: { experiments: number; tokens: number; cost_microusd: number; pending_tokens: number; pending_microusd: number } | null;
}

export interface ResearchContribution extends Pick<WorkerCandidate, 'agent_id' | 'binding_version' | 'configuration_digest'> {
	identity: string;
	operation: WorkerSelection['operation'];
	scope: ResearchScope;
	version: number;
	route: string | null;
	model: string | null;
	sources: { decision_id: string; brain_id: number }[];
	assignments: number;
	attempts: number;
	failed_attempts: number;
	completed: number;
	pending: number;
	held: number;
	stopped: number;
	verified: number;
	negative: number;
	inconclusive: number;
	unverified: number;
	calls: number;
	unresolved: number;
	settled_microusd: number | null;
}

export interface ResearchReport {
	allowance?: {
		remaining: { daily_tokens: number; weekly_tokens: number; daily_microusd: number; weekly_microusd: number } | null;
		committed?: { daily_tokens: number; weekly_tokens: number; daily_reset_at: string; weekly_reset_at: string } | null;
		hold: string | null;
	} | null;
	last_check?: { version: number; checked_at: string; result: 'running' | 'completed' | 'failed'; reason: string | null } | null;
	policy: ResearchPolicy;
	comparison: WorkerSelection;
	research: WorkerSelection;
	route: {
		status: 'hold' | 'eligible';
		access: 'unverified' | 'recording';
		route_id: string | null;
		reason: string;
		destination: 'local' | 'remote' | null;
		fallback_count: number;
	};
	planning: {
		reserved_microusd: number;
		settled_microusd: number;
		reserved_tokens: number;
		settled_tokens: number;
		unresolved: number;
		attempts: number;
		fallbacks: number;
		overruns: number;
	};
	calls?: Array<{
		id: string; decision_id: string; policy_version: number; requested_at: string; fallback_count: number;
		worker_identity: string; worker_revision: number; route_id: string; destination: string; price_version: string;
		state: string; reason: string | null; max_tokens: number; max_microusd: number;
		settled_tokens: number | null; settled_microusd: number | null;
	}>;
	week: {
		contributions?: { items: ResearchContribution[]; covered: number; unattributed: number; truncated: boolean };
		forward?: { persisted: number; not_repeated: number; unresolved: number; unverified: number; truncated: boolean };
		since: string;
		decisions: number;
		started: number;
		completed: number;
		verified: number;
		unverified?: number;
		inconclusive?: number;
		receipt_holds?: number;
		truncated?: boolean;
		held: number;
		settled_microusd: number | null;
		reserved_microusd: number;
		unresolved: number;
		tokens: number | null;
	};
	items: ResearchDecision[];
	next_cursor: string | null;
}

export type PolicyChange = { expected_version: number } & (
	| { mode: 'directed' | 'stopped'; grant: null }
	| { mode: 'assisted' | 'autonomous'; grant: ResearchGrant }
);
export type ResearchAnswer = {
	expected_version: number;
	policy_version: number;
	evidence_digest: string;
	action: 'accept' | 'reject';
};
export type ResearchBinding = { identity: string; expected_version: number; enabled: boolean; preference: number };

const path = '/research/policy';
const post = <T>(url: string, body: object, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<T> =>
	fetchApi(url, { method: 'POST', body: JSON.stringify(body), timeoutMs });

// The largest paper books require several bounded evidence reads. Keep
// policy writes (including Stop) and the status fallback on the short limit.
export function getResearchPolicy(cursor?: string | null): Promise<ResearchReport> {
	return fetchApi(path + (cursor ? '?cursor=' + encodeURIComponent(cursor) : ''), { timeoutMs: LONG_TIMEOUT_MS });
}
export function getResearchPolicyStatus(): Promise<ResearchPolicy> {
	return fetchApi(path + '/status');
}
export function changeResearchPolicy(change: PolicyChange): Promise<ResearchPolicy> {
	return post(path, change);
}
export function checkResearchWork(version: number): Promise<{ id: string | null; reason: string }> {
	return post(path + '/check', { expected_version: version }, LONG_TIMEOUT_MS);
}
export function getResearchDecision(id: string): Promise<DecisionDetail> {
	return fetchApi(path + '/decisions/' + resourceId(id), { timeoutMs: LONG_TIMEOUT_MS });
}
export function answerResearchDecision(id: string, answer: ResearchAnswer): Promise<ResearchDecision> {
	return post(path + '/decisions/' + resourceId(id), answer, LONG_TIMEOUT_MS);
}
export function submitResearchCandidate(
	id: string, digest: string
): Promise<{ task_id: number; disposition: 'created' | 'reused' }> {
	return post(path + '/decisions/' + resourceId(id) + '/candidate', { digest, confirm: 'SUBMIT_IDEA' }, LONG_TIMEOUT_MS);
}
export function bindResearchWorker(agentId: string, binding: ResearchBinding): Promise<WorkerSelection> {
	return post(path + '/workers/' + resourceId(agentId), binding);
}
