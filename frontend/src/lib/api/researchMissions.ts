import { fetchApi } from './core';

export const MISSION_STATES = [
	'draft', 'proposed', 'active', 'paused', 'blocked', 'awaiting_decision',
	'completed', 'cancelled', 'expired', 'failed',
] as const;
export type MissionState = (typeof MISSION_STATES)[number];
export type MissionSource = 'local' | 'synthetic';
export type MissionSubject = 'strategy' | 'setting';
export type MissionAction = 'start' | 'pause' | 'resume' | 'cancel' | 'close' | 'edit' | 'amend' | 'reconcile' | 'handoff';

export interface MissionLimits {
	max_experiments: number;
	max_tokens: number;
	max_cost_microusd: number;
	deadline: string;
}

export interface MissionScope {
	market: string;
	timeframe: string;
	rule_digest: string;
}

export interface SettingsStudy {
	setting: 'research_settings.strategy_creation_max_in_flight';
	baseline: 2;
	variant: 4;
}

export interface SettingsStudyCapability extends SettingsStudy {
	rule_digest: string;
	claim: string;
	control: string;
	description: string;
}

export interface MissionCapability extends MissionScope {
	coordination_shadow?: boolean;
	coordination_policy?: boolean;
	phase2_enabled?: boolean;
	settings_study?: SettingsStudyCapability | null;
	claim: string;
	control: string;
	description: string;
	minimum_trades: number;
	provider: string;
	fixture_tokens: number;
	sources: MissionSource[];
}

interface DraftInput {
	submission_id: string;
	objective: string;
	limits: MissionLimits;
	rule_digest: string;
}

export type MissionDraft = DraftInput & (
	| { subject?: 'strategy'; market: string; timeframe: string; source: MissionSource; strategy_id?: string }
	| { subject: 'setting'; study: SettingsStudy; source: 'synthetic'; strategy_id?: never }
);

interface SavedScope {
	schema_version?: number;
	subject?: MissionSubject | 'portfolio';
	study?: SettingsStudy | null;
	market: string | null;
	timeframe: string | null;
	rule_digest: string;
}

export interface MissionCommand {
	command_id: string;
	expected_version: number;
	action: MissionAction;
	reason?: string;
	limits?: MissionLimits;
	objective?: string;
	source?: MissionSource;
	reservation_id?: string;
}

interface Leg {
	/** Earlier receipts combined closed trades and terminal valuations in trades. */
	trades: number;
	marked_open?: number;
	net_pct: number | null;
}

type MeasuredLegs = Record<'proposed' | 'control', Record<'early' | 'later', Leg>>;

export interface MissionReport {
	subject?: 'strategy';
	proposed: Leg;
	control: Leg;
	difference_pp: number | null;
	preview_trials: number;
	simulation_count?: number;
	measurements?: { normal: MeasuredLegs; double_cost: MeasuredLegs };
	previews?: Array<{ preview_id: string; early: Leg; later: Leg }>;
	selection_end: string;
	summary: string;
}

export interface ReplayMetrics {
	attempts?: number;
	claims?: number;
	peak_running?: number;
	peak_queued?: number;
	max_queue_wait_min?: number;
	admissions?: number[];
	claim_minutes?: number[];
	valid_rejections?: number;
	elapsed_min?: number;
	effective_limit: number;
	valid: number;
	valid_per_hour: number | null;
	cost_per_valid_microusd: number | null;
	failures: number;
	duplicates: number;
	scan_p95_ms: number | null;
	peak_in_flight: number;
}

export interface ReplayPair {
	baseline: ReplayMetrics;
	variant: ReplayMetrics;
	gain_pct: number | null;
	repeat_gains_pct?: Array<number | null>;
}

interface ReplayConditions {
	// Early parallel simulations did not record a worker policy.
	worker_policy?: {
		mode: 'headless';
		identities: number;
		max_running_per_identity: number;
		execution_slots: number;
		dispatch: 'tick_or_completion';
		order: 'fifo';
	};
	resources?: {
		host_slots: number;
		tick_minutes: number;
		scan_minutes: number;
		daily_budget: number;
		spend_cap_microusd: number;
		outside_idea_share_pct: number;
	};
}

export interface SettingsReport extends ReplayConditions {
	subject: 'setting';
	summary: string;
	simulated: true;
	previews?: Array<{ preview_id: string; baseline: ReplayMetrics; variant: ReplayMetrics; restored_limit: number }>;
	primary: ReplayPair;
	confirmation: ReplayPair;
	rollback_verified: boolean;
}

export interface MissionExperiment {
	schema_version?: number;
	subject?: MissionSubject;
	declaration?: ExperimentPlan['declaration'];
	prior_observations?: number;
	review_summary?: { status: string; open_objections: number; usage_held: boolean };
	runs?: Array<{
		scenario: string;
		leg: string;
		status: 'measured' | 'in_progress' | 'unconfirmed' | 'not_started' | 'skipped';
	}>;
	id: string;
	mission_id: string;
	revision: number;
	parent_id?: string | null;
	authored_at?: string;
	frozen_at?: string | null;
	hypothesis_id: string;
	state: string;
	claim: string;
	control: string;
	minimum_trades: number | null;
	plan_digest: string | null;
	cutoff: string | null;
	conclusion: 'contradicted' | 'supported_in_scope' | 'inconclusive' | 'untested' | null;
	reason: string | null;
	report: MissionReport | SettingsReport | null;
	evidence: Array<{
		id?: string;
		scenario?: string | null;
		leg?: string | null;
		kind: string;
		reference: string;
		visibility: string;
		as_of: string | null;
		missing_reason: string | null;
	}>;
}

interface ExperimentPlan {
	source: MissionSource;
	rule_digest: string;
	cutoff: string;
	prior_evidence_ids: string[];
	declaration?: {
		primary_outcome: string;
		minimum_gain: number;
		alternative: string;
		tradeoffs: string;
		sample: string;
		preview_limit: number;
		subject: MissionSubject;
		disproof: string;
		stop: string;
		variants: string[];
		author: string;
		schema_version: 2;
	};
}

interface StrategyPlan extends ExperimentPlan, MissionScope {
	subject?: 'strategy';
	registered_sources?: Array<{
		source_type: 'reddit' | 'youtube' | 'podcast' | 'blog' | 'github' | 'forum' | 'book' | 'paper';
		reference: string;
		recorded_at: string;
		revision: string;
		has_caveats: boolean;
		use: 'context_only';
	}>;
	rule: string;
	primary: string;
	disproof: string;
	stop: string;
	causal_timing: string;
	start: string;
	later_start: string;
	bars: number;
	warmup: number;
	fee_bps: number;
	slippage_bps: number;
	include_funding: boolean;
	funding_source: string;
}

export interface SettingsPlan extends ExperimentPlan, SettingsStudy, ReplayConditions {
	subject: 'setting';
	simulation?: string;
	repeats: number;
	minimum_gain_pct: number;
	minimum_valid: number;
	quality?: string;
	rollback?: string;
	limits: {
		max_cost_per_valid_microusd: number;
		max_failures: number;
		max_duplicates: number;
		max_scan_p95_ms: number;
	};
}

/** Details are read on demand from the declaration for this exact revision. */
export interface MissionExperimentDetail extends MissionExperiment {
	scope: SavedScope & { objective: string; source: MissionSource };
	plan: StrategyPlan | SettingsPlan | null;
}

export interface MissionReservation {
	id: string;
	task_id: number;
	route: string;
	state: string;
	max_tokens: number;
	max_cost_microusd: number;
	settled_tokens: number | null;
	settled_microusd: number | null;
	requested_at?: string;
	settled_at?: string | null;
	provenance?: string | null;
	can_reconcile?: boolean;
	reason: string | null;
}

export interface ResearchMission extends SavedScope {
	initiator?: 'assisted' | 'autonomous';
	proposal_id?: string;
	proposal_version?: number;
	id: string;
	strategy_id: string | null;
	strategy_missing_reason?: string | null;
	handoff: {
		strategy_id: string;
		workflow_id: string;
		report_id: string;
		accepted_at: string;
		status: 'accepted';
	} | null;
	objective: string;
	source: MissionSource;
	state: MissionState;
	version: number;
	reason: string | null;
	stop_reason: string | null;
	summary: string | null;
	next_action: string;
	created_at: string;
	updated_at: string;
	limits: MissionLimits;
	usage: {
		experiments: number;
		tokens: number;
		pending_tokens: number;
		cost_microusd: number;
		pending_microusd: number;
	};
	pending_stops: number;
	deadline_elapsed: boolean;
	allowed_actions: MissionAction[];
	experiments: MissionExperiment[];
	attempts: Array<{
		id: string;
		experiment_id: string | null;
		task_id: number;
		task_display_id: string;
		missing_reason?: string | null;
		step: string;
		attempt_number: number;
		status: string;
		failure_class: string | null;
		started_at: string | null;
		ended_at: string | null;
	}>;
	reservations: MissionReservation[];
}

export interface MissionPage {
	enabled: boolean;
	disabled_reason: string | null;
	capability: MissionCapability;
	items: ResearchMission[];
	next_cursor: string | null;
}

export interface MissionEvent {
	sequence: number;
	version?: number;
	actor: string;
	action: string;
	from_state: string | null;
	to_state: string;
	reason: string | null;
	created_at: string;
}

export interface MissionEvents {
	items: MissionEvent[];
	version: number;
	/** Separate review event versions by experiment, including terminal missions. */
	review_versions?: Record<string, number>;
	next_cursor: string | null;
	has_more: boolean;
}

const path = '/research/missions';

export function resourceId(id: string): string {
	// Do not accept "." or ".." from a mission deep link as a resource ID.
	if (!/^[A-Za-z0-9_-]{1,128}$/.test(id)) throw new Error('Invalid research ID.');
	return id;
}

export function listResearchMissions(state?: MissionState, cursor?: string | null, limit = 25): Promise<MissionPage> {
	const query = new URLSearchParams({ limit: String(limit) });
	if (state) query.set('state', state);
	if (cursor) query.set('cursor', cursor);
	return fetchApi(`${path}?${query}`);
}

export function getResearchMission(id: string): Promise<ResearchMission> {
	return fetchApi(`${path}/${resourceId(id)}`);
}

export function getMissionEvents(id: string, cursor?: string | null, limit = 50): Promise<MissionEvents> {
	const query = new URLSearchParams({ limit: String(limit) });
	if (cursor) query.set('cursor', cursor);
	return fetchApi(`${path}/${resourceId(id)}/events?${query}`);
}

export function getMissionExperiment(id: string): Promise<MissionExperimentDetail> {
	return fetchApi(`/research/experiments/${resourceId(id)}`);
}

// The caller owns the key and the submitted body so an explicit retry can replay both.
export function createResearchMission(draft: MissionDraft): Promise<ResearchMission> {
	return fetchApi(path, { method: 'POST', body: JSON.stringify(draft) });
}

export function commandResearchMission(id: string, command: MissionCommand): Promise<ResearchMission> {
	return fetchApi(`${path}/${resourceId(id)}/commands`, { method: 'POST', body: JSON.stringify(command) });
}
