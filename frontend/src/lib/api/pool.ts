import { fetchApi } from './core';
import type { Counts, Scope } from './portfolio';

export type Band = 'fast' | 'regular' | 'slow';
export type Preset = 'balanced' | 'faster' | 'stricter';
export type Rule = { trips: number; days: number };
export type PaperPolicy = Record<Band, Rule> & {
	version: string;
	required_cycles: number;
	cost_multiple: string;
	alternative_min: number;
};
export interface Limits {
	revision: string;
	share: string;
	anchor: string;
	basis_cap: string;
	initial: string;
	coin: string;
	emergency: string;
	total: string;
	margin: string;
	day_loss: string;
	drawdown: string;
	gap: string;
	stop_slip: string;
	max_ioc: string;
	entry_min: string;
	exit_min: string;
	leverage: string;
	consent_ttl_ms: number;
}
export interface Size {
	tier: string;
	units: string;
	requested: string;
	basis: string;
	notional: string;
	exit_notional: string;
	limit: string;
	stop: string;
	target: string | null;
	initial: string;
	forward: string;
	stress: string;
	min_entry: string;
	min_exit: string;
	blockers: string[];
}
export type Risk = {
	checks: { name: string; used: string; limit: string }[];
	coins: { asset: string; long_units: string; short_units: string; signed_units: string; margin: string;
		leverage: string; long_trigger: string | null; short_trigger: string | null; stress: string }[];
	reasons: string[];
};
export interface PoolDecision {
	strategy: string;
	asset: string;
	intent: string;
	policy: string;
	snapshot: string;
	bar_ms: number;
	expires_ms: number;
	side: string;
	rank: number;
	reasons: string[];
	competitors: string[];
	status: 'accepted' | 'skipped' | 'unknown' | 'blocked';
	before: Risk;
	after: Risk;
	fit: {
		status: 'trial' | 'normal_only' | 'neither' | 'unknown';
		selected: Size | null;
		normal: Size | null;
		trials: Size[];
		reasons: string[];
	};
}
export interface EvidenceRow {
	strategy: string;
	name: string;
	asset: string | null;
	first: string;
	action: string;
	robustness: string | null;
	matched: number | null;
	need: number | null;
	pace: string | null;
	observed_ms: number | null;
	tracked_trips?: number;
	target_trips?: number | null;
	target_days?: number | null;
	frozen_policy?: string;
	result?: string;
	binding?: string;
	checkpoint?: number | null;
	monitoring_current?: boolean;
	excluded?: Record<string,number>;
	holds: string[];
	checked_ms: number | null;
}
export type Draft = {
	scope_id: string;
	scenario: { equity: string; fraction: string; side: 'long' | 'short' };
	policy?: PaperPolicy;
	limits?: Limits;
};
export type Settings = { policy: PaperPolicy; limits: Limits };
export interface Illustration {
	equity: string;
	basis: string;
	unrounded_notional: string;
	basis_after_ten: string;
	trial_equity: string | null;
	decision: PoolDecision;
	exception_possible: boolean;
}
export interface ObservedSignal {
	id: string;
	batch_id: string;
	strategy: string;
	asset: string;
	outcome: string;
	reason: string | null;
	group: string;
	at_ms: number;
	side: string;
	stage: string;
	family: string;
	result: string | null;
	timeframe: string | null;
	polls: number;
}
export interface SignalPage {
	scope_id: string;
	version: string;
	to_ms: number;
	group: string | null;
	offset: number;
	limit: number;
	total: number;
	rows: ObservedSignal[];
	activation_allowed: false;
}
export interface PoolSnapshot extends Settings {
	version: 1;
	scope: Scope;
	scope_id: string;
	revision: number;
	as_of_ms: number;
	activation_allowed: false;
	allocation: 'slots' | 'pool' | 'compare' | 'unknown';
	entry_veto: string | null;
	reasons: string[];
	available: boolean;
	exit_health: string;
	watcher_ms: number | null;
	mark_ms: number | null;
	equity_ms: number | null;
	equity: string | null;
	budget: Record<string, string | null>;
	floors: Record<string, string | null>;
	rollback: Settings | null;
	presets: Record<Preset, PaperPolicy>;
	coins: {asset: string; long: string; short: string; legs: number; venue_units: string | null;
		carry_units: string; disaster_stop: string | null; issue: string | null; strategies: string[]}[];
	evidence: { current: boolean; checked_ms: number | null; count: number; partition: Counts;
		current_robustness: Counts; overlapping: Counts; rows: EvidenceRow[] };
	week: { from_ms: number; to_ms: number; version: string; observed_fill_rate: string | null; schedule_verified:boolean; signals: number | null; scans: number; complete: number; repeated: number; last_ms: number | null;
		groups: Counts; examples: Record<string, { id: string; strategy: string; asset: string; outcome: string;
		reason: string | null; at_ms: number }>; fill_rate: string | null };
	comparison: { distinct: number; complete: number; scans: number; gaps: Counts; decisions: Counts };
	latest: {batch_id: string; revision: string; complete: boolean; as_of_ms: number;
		incumbent: Record<string,string>; decisions: PoolDecision[]; gaps: string[]} | null;
}
export interface SimultaneousSignals {
	stage: 'normal' | 'trial';
	markets: number;
	signals: number;
	admitted: number;
	spent: string;
	cap: string;
	tier: string | null;
	notional: string | null;
	first_hold: string | null;
}
export interface Preview extends Settings {
	competition: SimultaneousSignals[];
	scenario: Draft['scenario'];
	version: 1;
	scope_id: string;
	revision: number;
	digest: string;
	effective_ms: number;
	expires_ms: number;
	network: 'simulation';
	activation_allowed: false;
	before: Illustration;
	after: Illustration;
}
export type Action = 'publish' | 'normal_example' | 'rollback';
export type Change = {request_id: string; draft: Draft; expected_revision: number; preview_digest: string;
	preview_ms: number; action: Action; confirm: 'SIMULATION_ONLY'};
export type Confirmation = { version: number; scope_id: string; request_id: string; action: Action;
	network: 'simulation'; activation_allowed: false; normal_example: Size | null };

const path = '/portfolio/pool';
export const getPool = (scope: string) => fetchApi<PoolSnapshot>(path+'/snapshot?scope_id='+encodeURIComponent(scope));
export const getPoolExample = (reservation = false) => fetchApi<Record<string, unknown>>(
	path+'/replay-example'+(reservation ? '?reservation=true' : '')
);
export const previewPool = (draft: Draft) => fetchApi<Preview>(path+'/preview', {
	method: 'POST', body: JSON.stringify(draft)
});
export const changeSandbox = (cmd: Change) => fetchApi<Confirmation>(path+'/sandbox/commands', {
	method: 'POST', body: JSON.stringify(cmd)
});
export const getPoolDetail = (scope: string, batch: string, intent: string) =>
	fetchApi<{scope_id:string; batch_id:string; decision:PoolDecision; complete:boolean; at_ms:number}>(
		path+'/decisions/'+encodeURIComponent(batch)+'/'+encodeURIComponent(intent)+'?scope_id='+encodeURIComponent(scope)
	);

export type DrillStep = {
	event: 'open_A' | 'open_B' | 'close_A' | 'close_B';
	price: string;
	side: 'buy' | 'sell';
	size: string;
	net: string;
	long: string;
	short: string;
	notional: string;
	reduce_only: boolean;
	intent: string;
	receipt: string;
	fee: string;
	gross: string;
	net_pnl: string;
	equity: string;
	funding: string;
	margin: string;
	stress: string;
	stop: string | null;
	watched: number;
	matched: boolean;
	posture: 'paused' | 'running';
};
export type Drill = {
	version: 1;
	network: 'simulation';
	synthetic: true;
	activation_allowed: false;
	order_count: number;
	protection_count: number;
	settled_cycles: number;
	disarmed: boolean;
	clean: boolean;
	steps: DrillStep[];
	fees: string;
	net_pnl: string;
	exit_first: 'A' | 'B';
};

export const getPoolDrill = (longFirst: boolean) =>
	fetchApi<Drill>(path + '/drill?long_first=' + String(longFirst));

export function getObservedSignals(scope: string, week: PoolSnapshot['week'], group: string, search: string, offset: number) {
	const params = new URLSearchParams({
		scope_id: scope, version: week.version, to_ms: String(week.to_ms), offset: String(offset), search, limit: '8'
	});
	if (group) params.set('group', group);
	return fetchApi<SignalPage>(path + '/signals?' + params.toString());
}

/** Operator-only projection. This document deliberately contains no command card or private key material. */
export interface LiveCoin {
	asset: string;
	long: string;
	short: string;
	venue: string | null;
	leverage: string | null;
	mark: string | null;
	stop: string | null;
	confirmation_ms: number | null;
	deadline_ms: number | null;
	covered: boolean;
	margin: string | null;
	stress: string | null;
	after_long_exit: string;
	after_short_exit: string;
}

export interface LiveLeg {
	strategy: string;
	asset: string;
	side: 'long' | 'short';
	units: string;
	entry: string;
	stop: string;
	target: string | null;
	leverage: string | null;
	net: string | null;
	fees: string;
	funding: string;
	due_ms: number | null;
}

export interface LiveStrategy {
	strategy: string;
	asset: string;
	stage: 'paper' | 'select' | 'exception' | 'trial' | 'verified' | 'normal';
	required: number;
	credited: number;
	tier: string | null;
	holds: string[];
	reviewed: boolean;
	consent_used: boolean;
	consent_until_ms: number | null;
}

export interface LiveChoice {
	strategy: string;
	at_ms: number;
	decision: PoolDecision['status'];
	fit: PoolDecision['fit']['status'];
	side: LiveLeg['side'];
	reasons: string[];
	tier: string | null;
	normal: string | null;
	requested: string | null;
	minimum: string | null;
	exit_value: string | null;
	loss: string | null;
	initial: string | null;
	forward: string | null;
	stop: string | null;
	costs: string | null;
	units: string | null;
	min_exit: string | null;
}

export interface PilotView {
	network: 'mainnet' | 'testnet';
	account_tag: string;
	release_tag: string;
	at_ms: number;
	state: 'running' | 'paused' | 'reduce_only' | 'flatten' | 'halted';
	active: boolean;
	incident: string | null;
	blockers: string[];
	last_result: string | null;
	controls_ms: number | null;
	lease_until_ms: number | null;
	watch_ms: number | null;
	watch_until_ms: number | null;
	outstanding_funding: number;
	observation_ms: number | null;
	observation_kind: 'full' | 'recovery' | 'unobserved';
	feed_ms: number | null;
	connected: boolean;
	gaps: number;
	request_room: number;
	effective_ms: number;
	expires_ms: number;
	protect_until_ms: number;
	pending: boolean;
	equity: string | null;
	available: string | null;
	max_loss: string;
	max_stress: string;
	days: number;
	eligible_signals: number;
	due_count: number;
	checks: Risk['checks'];
	markets: LiveCoin[];
	legs: LiveLeg[];
	roster: LiveStrategy[];
	choices: LiveChoice[];
	activity: {
		at_ms: number;
		kind: 'fill' | 'adjustment' | 'funding' | 'fee' | 'residual' | 'forced' | 'suspense';
		asset: string;
		units: string;
		price: string | null;
		charges: string;
		funding: string;
		strategies: string[];
		allocations: { strategy: string; units: string; charges: string; funding: string }[];
	}[];
}

export interface PilotStatus {
	read_only_network?: 'mainnet' | 'testnet';
	version: 1;
	allocation: 'pool' | 'slots' | 'compare' | 'unknown';
	as_of_ms: number;
	verified: boolean;
	reason: string | null;
	current: PilotView | null;
	valid_ms: number;
	activation_allowed: false;
}

export const getPilotStatus = (signal: AbortSignal) =>
	fetchApi<PilotStatus>(path+'/status', { cache: 'no-store', signal, timeoutMs: 2800 });
