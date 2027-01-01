import { fetchApi, LONG_TIMEOUT_MS } from './core';

type Counts = Record<string, number>;
export interface Evidence {
	generated_at: string;
	days: number;
	admissions: Array<{ strategy_id: string; asset: string; state: string; size_pct: number;
		open_count: number; home_count: number; home_pct: number | null; pooled_pct: number | null;
		sensitivity_pct: number | null; issues: string[]; retained_pct?: number | null; increase_hold?: string | null }>;
	retirement_reviews?: Array<{ strategy_id: string; event_id: number; at: string; flagged: string[];
		recorded_pct: number; threshold_pct: number; reproduced: boolean; sensitivity_pct: number | null;
		disposition: 'review_drawdown' | 'unresolved' }>;
	desk: { counts: Counts; usd: Counts; gaps: Counts; truncated: boolean;
		unresolved: Array<{ id: string; strategy_id: string; reason: string; age_days: number; category: string }> };
	stops: Array<{ id: string; strategy_id: string; at: string; asset: string; reason: string; close_reason?: string;
		entry: number | null; exit: number | null }>;
	funding: Array<{ strategy_id: string; venue: string; reason: string; complete?: number; missing?: number;
		unknown?: number; overdue?: number; example?: string }>;
	clusters: number;
	clustered_closes: number;
	workflow_counts: Counts;
	repeated_checks: number;
	slippage: Array<{ asset: string; usd_band: string; exit: string; n: number; p90_bps: number }>;
	baseline: { generated_at: string | null; window_days: number | null; baseline_coverage: Counts | null };
	quotes: Counts;
	execution?: Record<string, {paired_samples: number; arrival_samples: number; fills: number;
		delay_bps: string | null; fill_bps: string | null}>;
	studies: null | { end_exclusive: string; fee_bps: number; slippage_bps: number; pending: string[];
		comparisons: Array<{ name: string; sample: string; pairs: number; weeks: number;
		assets: number; mean_delta_bps: number; double_cost_bps: number; status: string }> };
	paper?: { status: string; observations: number; markets?: number; started?: string;
		comparisons?: Array<{name: string; pairs: number; weeks: number; mean_delta_bps: number; double_cost_bps: number; status: string}> };
	policies: { counts: Counts; arms: Record<string, Counts>; profiles: Counts };
	research: { task_hours: number; tasks_timed: number; tasks: number; measured: number;
		profitable_lineages: number; per_hour: number | null; similar_pairs: number };
}

export interface Proposal {
	trade_id: string;
	status: 'proposal' | 'unavailable';
	reason?: string;
	proposed_funding_usd?: number;
	source_confirmed?: boolean;
}

export const getForwardEvidence = () =>
	fetchApi<Evidence>('/portfolio/forward-evidence', { timeoutMs: LONG_TIMEOUT_MS });
export const retryPaperFunding = (id: string) =>
	fetchApi<Proposal>('/portfolio/forward-evidence/funding/' + encodeURIComponent(id));
