import { ApiError, fetchApi } from './core';

export type DecimalValue = string | null;
export type EvaluationMode = 'observe' | 'replay' | 'shadow' | 'paper' | 'rehearsal';
export type ViewName = 'pool' | 'exposure' | 'decisions' | 'performance' | 'replay' | 'policy' | 'rehearsal';
export type Dimension = 'asset' | 'side' | 'cluster' | 'family' | 'stage';
export type Counts = Record<string, number>;

export interface Scope {
	network: 'simulation' | 'unknown' | 'testnet' | 'mainnet';
	profile: string;
	book: string;
	wallet: string;
}

interface BatchSummary {
	batch_id: string;
	as_of_ms: number;
	snapshot_id: string;
	complete: boolean;
	received: number;
	expected: number;
	counts: Counts;
	duration_ms?: number;
	missing?: string[];
	failed?: string[];
	reasons: string[];
}

interface Budget {
	open_usd: DecimalValue;
	reserved_usd: DecimalValue;
	forward_usd: DecimalValue;
	probation_usd: DecimalValue;
	limit_usd: DecimalValue;
	remaining_usd: DecimalValue;
	margin_usd: DecimalValue;
	gross_usd: DecimalValue;
	utilization: DecimalValue;
}

export interface PortfolioLeg {
	trade_id: string;
	strategy_id: string;
	asset: string;
	side: string;
	family: string;
	cluster: string;
	stage: string;
	book: string;
	units: string;
	entry: string;
	mark: DecimalValue;
	stop: DecimalValue;
	risk_usd: DecimalValue;
	pending: boolean;
	source?: string | null;
	claimed_ms?: number | null;
	submitted_ms?: number | null;
	ack_ms?: number | null;
	submitted_units?: DecimalValue;
	reported_units?: DecimalValue;
	limit_price?: DecimalValue;
	approved_stop?: DecimalValue;
	issue?: string | null;
	decision_id: string | null;
}

export interface ExitReport {
	outcome: string;
	exit_requested_ms: number | null;
	submitted_ms: number | null;
	ack_ms: number | null;
	duration_us: number | null;
	requested_units: DecimalValue;
	filled_units: DecimalValue;
	fill_price: DecimalValue;
	quotes?: QuoteEvidence;
}

interface StopEvidence {
	stop_ack_ms?: number | null;
	protection_verified_ms?: number | null;
	protection_kind?: string | null;
}

export interface StrictOrder extends StopEvidence {
	last_exit?: ExitReport | null;
	trade_id: string;
	source: string;
	strategy_id: string;
	side: string;
	asset: string;
	book: string;
	decision_id: string | null;
	state: 'preflight' | 'leverage_confirmed' | 'submission_unknown' | 'acknowledged'
		| 'entry_refused' | 'open' | 'closed' | 'submission_unmatched' | 'unmatched_claim';
	claimed_ms: number;
	confirmed_ms: number | null;
	submitted_ms: number | null;
	ack_ms: number | null;
	refused_ms: number | null;
	units: string;
	worst_price: string;
	stop: string;
	reserved_usd: string;
	price_limit: DecimalValue;
	submitted_units: DecimalValue;
	reported_price: DecimalValue;
	reported_units: DecimalValue;
}

export interface PortfolioSnapshot {
	schema_version: number;
	revision: string;
	runtime?: {
		api: string | null;
		daemon: string | null;
		disk: string | null;
		api_matches_disk: boolean | null;
		daemon_matches_disk: boolean | null;
		scanner_receipts?: boolean;
	};
	snapshot_id: string;
	scope_id: string;
	scope: Scope;
	policy_revision: string | null;
	engine: string;
	as_of_ms: number;
	owner: string;
	mode: EvaluationMode;
	available: boolean;
	reasons: string[];
	entry_permission: string;
	exit_health: string;
	equity_usd: DecimalValue;
	mark_ms: number | null;
	synced_ms: number | null;
	reconciled_ms?: number | null;
	sweep_ms: number | null;
	watcher_ms: number | null;
	equity_ms: number | null;
	budget: Budget;
	floors: Record<string, DecimalValue>;
	latest: BatchSummary | null;
	last_complete: BatchSummary | null;
	orders?: StrictOrder[];
	wallets?: Array<{ book: string; equity_usd: string; reported_margin_usd: string; local_margin_usd: DecimalValue;
		charged_usd: DecimalValue; limit_usd: string; remaining_usd: DecimalValue }>;
	legs: PortfolioLeg[];
	groups: Array<{dimension: Dimension; name: string; long_usd: string; short_usd: string; risk_usd: string}>;
	assets: Array<{asset: string; signed_units: string; main_units?: string; issue?: string | null; carry_units: string; venue_units: DecimalValue;
		disaster_stop: DecimalValue; carry_pending_ms: number | null}>;
}

export interface Allocation {
	decision_id: string;
	snapshot_id: string;
	batch_id: string;
	intent_id: string;
	mode: EvaluationMode;
	strategy_id: string;
	asset: string;
	side: string;
	outcome: string;
	reasons: string[];
	source: string;
	stage: string;
	family: string;
	stage_pct?: DecimalValue;
	full_units?: DecimalValue;
	full_risk_usd?: DecimalValue;
	stage_units?: DecimalValue;
	authorized_units?: DecimalValue;
	approved_units: DecimalValue;
	rounded_units?: DecimalValue;
	lot_check?: LotCheck;
	lot_check_source?: 'legacy_quantities';
	fitted_units?: DecimalValue;
	fitted_risk_usd?: DecimalValue;
	minimum_gap_units?: DecimalValue;
	minimum_gap_usd?: DecimalValue;
	filled_units?: DecimalValue;
	fill_price?: DecimalValue;
	minimum_units?: DecimalValue;
	minimum_risk_usd?: DecimalValue;
	risk_usd?: DecimalValue;
	stage_risk_usd?: DecimalValue;
	worst_price?: DecimalValue;
	rounded_stop?: DecimalValue;
	margin_usd?: DecimalValue;
	cost_per_unit?: DecimalValue;
	reference_price?: DecimalValue;
	reference_usd?: DecimalValue;
	trade_id?: string;
	engine?: string;
	rank?: number;
	constraints?: [string, string][];
	as_of_ms?: number;
	complete?: boolean;
}

export const lotChecks = ['fits', 'full_short', 'stage_short', 'bound_short', 'unknown_short', 'unchecked'] as const;
export type LotCheck = typeof lotChecks[number];

export interface DecisionPage {
	lot_checks?: Partial<Record<LotCheck, number>> | null;
	incomplete_observations?: number;
	mode: EvaluationMode;
	run_id: string;
	items: Allocation[];
	total: number;
	as_of_ms: number;
	scope_id: string;
	next_cursor: string | null;
	counts: Counts;
	reasons: Counts;
}

interface ExecutionTime {
	submitted_ms?: number;
	ack_ms?: number;
	duration_us?: number;
	quote_age_ms?: number;
	limit?: string;
	submitted_units?: string;
	fill_price?: string;
	filled_units?: string;
}

export interface QuoteEvidence {
	stages: Array<{
		stage: 'signal' | 'decision' | 'arrival';
		at_ms: number | null;
		quote: {
			at_ms: number; received_ms: number; age_ms: number;
			mid: string; bid: string; ask: string; bid_units: string; ask_units: string;
		} | null;
	}>;
	costs: Record<'delay_usd' | 'fill_usd' | 'fees_usd' | 'unfilled_usd' | 'shortfall_usd' | 'markout_usd', DecimalValue>;
}

export interface Receipt {
	market_evidence?: QuoteEvidence;
	simulated_execution?: {
		state: 'no_order' | 'unfilled' | 'refused' | 'partial' | 'filled' | 'unknown';
		filled_units: DecimalValue;
		fill_price: DecimalValue;
	} | null;
	run_id: string;
	mode: EvaluationMode;
	scope_id: string;
	snapshot_id: string;
	as_of_ms: number;
	policy_revision: string | null;
	policy: {per_order_usd: string; total_usd: string; require_slots: boolean; ranking: string} | null;
	decision: Allocation;
	complete: boolean;
	intent: {reference_usd?: string; full_risk_usd?: string; stage_fraction?: string; strategy_cap_usd?: string;
		result_revision?: string; sizing_mode?: string; profile_revision?: string; closed_count?: number;
		occupied_usd?: DecimalValue; legacy_reference_usd?: DecimalValue; legacy_units?: DecimalValue; known_ms?: number; expires_ms?: number} | null;
	snapshot: {scope: Scope; equity_usd: DecimalValue};
	competitors: Array<{decision_id: string; strategy_id: string; outcome: string}>;
	events: Array<{kind: string; occurred_ms: number; received_ms: number; payload: Record<string, unknown>}>;
	current_trade: {status: string; exits?: ExitReport[]; stop_changes?: Array<{
		at_ms: number; source: string; units: string; previous_stop: string; stop: string; mark: string; risk_usd: string;
	}>; authorization?: StopEvidence & {
		claimed_ms: number; confirmed_ms: number | null; units: string; worst_price: string; upper_price: string;
		stop: string; reserved_usd: string; order_claimed_ms: number | null; price_limit: DecimalValue; refused_ms?: number | null;
	} | null; entry: ExecutionTime | null; exit: ExecutionTime | null;
		entry_price: DecimalValue; exit_price: DecimalValue; pending: boolean} | null;
}

export interface Coverage {
	closes: number;
	verified: number;
	modeled: number;
	unknown: number;
	positive: number;
	positive_verified: number;
	desk_usd: DecimalValue;
	verified_usd: DecimalValue;
	matched_desk_usd: DecimalValue;
	notional_usd: DecimalValue;
	verified_notional_usd: DecimalValue;
	risk_usd: DecimalValue;
	verified_risk_usd: DecimalValue;
	missing_risk: number;
}

export interface ExecutionSample {
	reports: number;
	fills: number;
	partials: number;
	declined: number;
	unknown: number;
	arrival_samples: number;
	paired_samples: number;
	filled_usd: DecimalValue;
	covered_usd: DecimalValue;
	fill_usd: DecimalValue;
	fill_bps: DecimalValue;
	delay_usd: DecimalValue;
	delay_bps: DecimalValue;
	response_samples: number;
	median_response_ms: DecimalValue;
	p95_response_ms: DecimalValue;
	protection_samples: number;
	p95_protection_ms: DecimalValue;
}

export interface ExecutionQuality {
	entry: ExecutionSample;
	exit: ExecutionSample;
	groups: Array<ExecutionSample & {
		phase: 'entry' | 'exit';
		side: 'buy' | 'sell';
		asset: string;
		wallet: string;
		source: string;
	}>;
}

export interface PerformanceAudit extends Coverage {
	quality?: ExecutionQuality;
	scope: string;
	from: string;
	to: string;
	attribution_complete: boolean;
	groups: Array<Coverage & {dimension: string; name: string}>;
	trades: Array<{trade_id: string; network: string | null; wallet_alias: string | null; strategy_id: string; stage: string; asset: string; evidence: string;
		closed_at: string; reason: string | null; desk_usd: DecimalValue; net_usd: DecimalValue}>;
	sizing: {comparable: number; missing: number; increased: number; above_full: number; below_minimum: number};
}

export type Filters = {
	lot_check?: LotCheck;
	mode?: EvaluationMode;
	run_id?: string;
	scope_id?: string;
	batch_id?: string;
	outcome?: string;
	asset?: string;
	strategy_id?: string;
	reason?: string;
	stage?: string;
	family?: string;
	side?: string;
	since_ms?: number;
	as_of_ms?: number;
	limit?: number;
	cursor?: string;
};

export interface Preview {
	items: Allocation[];
	hypothetical: true;
	counts: Counts;
	risk_usd: string;
	policy_revision: string;
}

function query(input: Filters): string {
	const params = new URLSearchParams();
	for (const [key, value] of Object.entries(input)) {
		if (value !== undefined && value !== '') params.set(key, String(value));
	}
	return params.toString();
}

export function portfolioError(cause: unknown): string {
	if (cause instanceof ApiError) {
		if (cause.status === 503 && cause.message === 'portfolio_schema_incomplete') {
			return 'Portfolio tables are missing. Verify the backup and database upgrade. Live journal evaluations may be preliminary.';
		}
		if ([401, 403].includes(cause.status)) return 'Operator access required.';
		if (cause.status === 404) return 'Portfolio evidence unavailable on this backend.';
		if (cause.status === 409) return 'The snapshot or policy changed. Refresh before trying again.';
		if (cause.status === 422) return 'Check the supplied inputs and time window.';
	}
	return 'Connection lost or evidence unavailable.';
}

export const getPortfolio = () => fetchApi<PortfolioSnapshot>('/portfolio/snapshot');
export const getDecisions = (filters: Filters) => fetchApi<DecisionPage>('/portfolio/decisions?' + query(filters));
export const getReceipt = (id: string, runId?: string) =>
	fetchApi<Receipt>('/portfolio/decisions/' + encodeURIComponent(id) + (runId ? '?run_id=' + encodeURIComponent(runId) : ''));
export const getCoverage = (days: number) => fetchApi<PerformanceAudit>('/portfolio/performance?days=' + days);
export const previewLimits = (receipt: Receipt, total: string, perOrder: string) =>
	fetchApi<Preview>('/portfolio/previews', {
		method: 'POST',
		body: JSON.stringify({
			batch_id: receipt.decision.batch_id, snapshot_id: receipt.snapshot_id, revision: receipt.policy_revision,
			total_usd: total, per_order_usd: perOrder
		})
	});

export interface ResearchArm {
	arm: string;
	profile_sized?: number;
	entry_signals?: number;
	suppressed?: Counts;
	exit_triggers?: Counts;
	run_id: string;
	candidates: number;
	eligible: number;
	proposed: number;
	attempts: number;
	fills: number;
	partials: number;
	refusals: number;
	skipped: number;
	held: number;
	closes: number;
	remaining_positions: number;
	shortfall_usd: DecimalValue;
	shortfall_bps: DecimalValue;
	tight_shortfall_usd: DecimalValue;
	markout_usd: DecimalValue;
	peak_signed_usd: string;
	peak_gross_usd: string;
	max_signal_age_ms?: number | null;
	peak_pool_stress_usd?: string;
	peak_exit_margin_usd?: string;
	funnel?: Record<'candidates'|'ungated'|'size_feasible'|'proposed'|'attempts'|'fills'|'costed_fills'|'closes', number>;
	p95_latency_ms: number | null;
	invested_fraction: DecimalValue;
	initial_usd: string;
	net_usd: string;
	end_usd: string;
	fees_usd: string;
	turnover_usd: string;
	funding_usd: string;
	tail_loss_usd: string;
	max_drawdown: string;
	participation: DecimalValue;
	gaps: Counts;
	safety_incidents: Counts;
	by_family: Record<string, Counts>;
	daily_usd: Record<string, string>;
	cumulative_usd?: Record<string, string>;
	break_even_cost_bps: DecimalValue;
	risk_range_usd: DecimalValue;
	reasons: Counts;
}

interface Run {
	run_id: string;
	created_ms: number;
	mode: EvaluationMode;
	provenance: string;
	frames: number;
}

export interface PairedDiagnostic {
	benchmark: string;
	available: boolean;
	daily_usd?: DecimalValue;
	adverse_daily_usd?: DecimalValue;
	excluding_best_usd?: DecimalValue;
	best_day?: number;
	best_usd?: DecimalValue;
	worst_usd?: DecimalValue;
	ahead?: number;
	tied?: number;
	behind?: number;
}

export interface TrialRow {
	trial_id: string;
	engine: string;
	registered_ms: number;
	evaluation_ms: number;
	end_ms: number;
	candidate: string;
	benchmark: string;
	input_id: string | null;
	run_id: string | null;
}

export interface TrialPlan {
	mode: 'paper' | 'shadow' | 'replay';
	profiles: Array<{strategy_id: string; position_rules?: {
		cooldown_ms: number; max_holding_ms: number | null;
		exit_on_opposite: boolean; reenter_on_exit: boolean;
	} | null}>;
	expected_scans: number[];
	fee_bps: string;
	adverse_fee_bps: string;
	policy: {scope: Scope; revision: string};
	standards: {primary: string; benchmark: string; evaluation_ms: number; end_ms: number; comparisons: number;
		min_daily_gain_usd: string; operating_cost_usd_per_day: string; horizon_after_decision_ms: number;
		markout_after_arrival_ms: number; benchmark_tolerance_ms: number};
}

export interface ReservationPath {
	idle_ms: number;
	released_ms: number;
	release_signal: string | null;
	reason: 'first_signal' | 'expiry';
	idle_cost_usd: string;
	displaced: string[];
	displaced_pnl_usd: string;
	gained: string[];
	gained_pnl_usd: string;
	changed: string[];
	changed_pnl_usd: string;
	delta_fees_usd: string;
	delta_funding_usd: string;
	delta_net_usd: DecimalValue;
}

export interface Comparison extends Run {
	signal_basis?: 'raw_triggers' | 'mixed' | 'recorded';
	retired_minimum?: {
		events: number;
		repeated: number;
		missing: number;
		unchanged: number;
		cap_refusals: number;
		increased: number;
		above_full: number;
		requested_mean_usd: DecimalValue;
		retired_mean_usd: DecimalValue;
		largest_increases: Array<{
			strategy_id: string;
			asset: string;
			at_ms: number;
			above_full: boolean;
			requested_usd: string;
			retired_usd: string;
			difference_usd: string;
		}>;
	};
	registration?: {
		trial_id: string | null;
		reason: string | null;
		registered_ms: number | null;
		received_ms: number;
		overlapping_plans: number | null;
		source_verified: false;
	} | null;
	from_ms: number;
	to_ms: number;
	fee_bps: string;
	adverse_fee_bps: string;
	comparison: {
		primary: string;
		benchmark: string;
		result: string;
		reasons: string[];
		diagnostics?: PairedDiagnostic[];
		registered_control?: string;
		control_superiority_tested?: boolean;
		flat_control_observed?: boolean;
		family_sensitivity?: {family:string; excluding_family_usd:string}[];
		reservation?: {
			default_usd:string; beneficiary:string; cap_usd:string; activation_allowed:false;
			outcome:'disabled'|'keep_zero'|'review_only'; reasons:string[];
			base?:ReservationPath; adverse?:ReservationPath; lower_95_usd?:DecimalValue;
		};
		daily_gain_usd: DecimalValue;
		adverse_daily_gain_usd: DecimalValue;
		lower_95_usd: DecimalValue;
		block_days: number;
		effective_blocks: number | null;
		expected_scans?: number | null;
		received_scans?: number;
		missing_scans?: number[] | null;
		unexpected_scans?: number[] | null;
		days: number;
		regimes: number;
		missing_days: number[];
	};
	standards: Record<string, string | number | null> | null;
	arms: ResearchArm[];
	adverse: ResearchArm[];
}

export type ReplayJob = import('./types').Job;
export const listTrials = () => fetchApi<{items: TrialRow[]}>('/portfolio/trials');
export const trialPlan = (id = 'example') => fetchApi<TrialPlan>('/portfolio/trials/' + encodeURIComponent(id));
export const registerTrial = (plan: TrialPlan) => fetchApi<{trial_id: string; registered_ms: number}>(
	'/portfolio/trials', { method: 'POST', body: JSON.stringify(plan) }
);
export const listReplays = () => fetchApi<{items: Run[]; jobs: ReplayJob[]}>('/portfolio/comparisons');
export const getComparison = (id: string) => fetchApi<Comparison>('/portfolio/comparisons/' + encodeURIComponent(id));
export const getExample = () => fetchApi<Record<string, unknown>>('/portfolio/replays/example');
export function startReplay(replay?: Record<string, unknown>) {
	return fetchApi<ReplayJob & {run_id: string}>('/portfolio/replays', {
		method: 'POST', body: JSON.stringify(replay ? { replay } : { example: 'acceptance' })
	});
}

export interface StatementMark {
	wallet: string;
	at_ms: number;
	equity: string;
	unrealized: string;
	carry: string;
	complete: boolean;
}
export interface Statement {
	schema_version: 1;
	network: 'simulation' | 'mainnet' | 'testnet';
	precision_usd: string;
	precision_source: string;
	history_complete: boolean;
	opening: StatementMark[];
	closing: StatementMark[];
	events: Array<{wallet: string; at_ms: number; event_id: string; kind: string; amount: string;
		transfer_id?: string; reference?: string}>;
}
interface WalletAmounts {
	wallet_net_usd: DecimalValue;
	explained_usd: DecimalValue;
	residual_usd: DecimalValue;
}
export interface StatementReport extends WalletAmounts {
	source: 'operator_statement';
	network: Statement['network'];
	wallets: number;
	events: number;
	from_ms: number;
	to_ms: number;
	reconciled: boolean;
	reasons: string[];
	components_usd: Record<string,string>;
	unrealized_change_usd: string;
	carry_change_usd: string;
	precision_usd: string;
	by_wallet: Array<WalletAmounts & {wallet: string; external_usd: string; transfer_usd: string}>;
	ledger: (Coverage & {unattributed: number; attribution_complete: boolean; trades: PerformanceAudit['trades']}) | null;
}
export const getStatementExample = () => fetchApi<Statement>('/portfolio/reconciliations/example');
export const checkStatement = (statement: Statement) => fetchApi<StatementReport>('/portfolio/reconciliations', {
	method: 'POST', body: JSON.stringify(statement)
});

export type RecoveryStage = 'claimed' | 'partial' | 'rollback' | 'recovered' | 'cancelled' | 'protected_exit';
export interface Rehearsal {
	replay: {
		run_id: string;
		frames: number;
		fee_bps: string;
		adverse_fee_bps: string;
		outcomes: Array<{arm: string; fills: number; net_usd: string; higher_fees_net_usd: string}>;
	};
	schema_version: 1;
	report_id: string;
	engine: string;
	provenance: 'synthetic';
	activation_allowed: false;
	recovery: {
		quantity: string;
		fill: string;
		risk_per_unit_usd: string;
		limit_usd: string;
		events: number;
		calls: string[];
		duplicate_counted: boolean;
		steps: Array<{
			stage: RecoveryStage;
			owner: string;
			policy: string;
			generation: number;
			open_usd: string;
			reserved_usd: string;
			protection: boolean;
			uncertain: number;
		}>;
	};
	target: {
		initial_units: string;
		target_units: string;
		order_units: string;
		after_fill_units: string;
		remainder: string;
		state: string;
		fees_usd: string;
		fresh_approval_required: boolean;
	};
	comparison: Comparison['comparison'];
}
export const runRehearsal = () => fetchApi<Rehearsal>('/portfolio/rehearsals', {
	method: 'POST', body: JSON.stringify({ example: 'safety' })
});
