import { fetchApi } from './core';

export type Venue = 'mainnet' | 'testnet';

export interface AccountRead {
	account_mode?: AccountMode;
	upgrade?: UpgradeRead | null;
	source: 'hyperliquid';
	network: Venue;
	account_tag: string;
	observed_ms: number;
	as_of_ms: number;
	valid_ms: number;
	activation_allowed: false;
	cash: { total: string; hold: string } | null;
	margin: string | null;
	positions: {
		asset: string; side: 'long' | 'short'; units: string;
		entry: string; value: string; unrealized: string;
	}[] | null;
	orders: {
		asset: string; side: 'buy' | 'sell'; units: string;
		limit: string; trigger: string | null; reduce_only: boolean;
	}[] | null;
	fills: {
		at_ms: number; asset: string; direction: string; price: string;
		units: string; realized: string; fee: string; token: string;
	}[] | null;
}

export const getExchangeAccount = (signal: AbortSignal) =>
	fetchApi<AccountRead>('/portfolio/pool/account', { cache: 'no-store', signal, timeoutMs: 11500 });


export type AccountMode = 'standard' | 'unified' | 'portfolio_margin' | 'dex_abstraction' | 'unknown';
export type TrialReviewRow = {
	strategy:string; asset:string; prior_pct:string; cap_usd:string | null; reviewable:boolean;
};
export type MinimumScreen = {
	strategy:string; asset:string; at_ms:number; status:'meets_floor'|'higher_trial'|'cap_exceeded'|'below_floor'|'normal_only'|'unknown';
	first_pct?:string|null;
	levels?:{pct:string; units:string; entry_usd:string; meets_floor:boolean; within_cap:boolean}[];
	units?:string; entry_usd?:string; old_basis_usd?:string; reference?:string;
};
export interface UpgradeRead {
	version:1;
	activation_allowed:false;
	preview:false;
	reason:string;
	strategy_count:number;
	market_count:number;
	prior_ms:number|null;
	matched:number;
	tier_counts:Record<string,number>;
	closed:number;
	wallet_result_closes:number;
	exit_reviews:string[];
	research_matched:number;
	research_reviews:{strategy:string; reason:string}[];
	reviews:{strategy:string; reason:string}[];
	basis_usd:string|null;
	minimums:MinimumScreen[];
	market_limit:number;
	expansion_cycles?:number;
	trial_review?:TrialReviewRow[];
	minimum_days:number;
	minimum_signals:number;
	blockers:string[];
}



export interface MarketInspection {
	version:1;
	activation_allowed:false;
	account_tag:string;
	observed_ms:number;
	valid_ms:number;
	network:Venue;
	rows:{
		asset:string;
		mode:'cross'|'isolated'|null;
		leverage:number|null;
		tested:string[]|null;
		issues:('above_limit'|'requires_cross'|'isolated_proof_required'|'unsupported_isolated_leverage'|'leverage_review'|'missing_binding'|'unverified')[];
	}[];
}

export const getMarketInspection = (signal:AbortSignal) =>
	fetchApi<MarketInspection>('/portfolio/pool/account/markets', { cache:'no-store', signal, timeoutMs:16000 });


export type HistoricalTest = 'walk_forward' | 'param_jitter' | 'cost_stress' | 'monte_carlo' | 'regime_split';
export interface ArchivedTrial {
	strategy: string;
	asset: string;
	engine?: number;
	status: 'recorded_pass' | 'recorded_failure' | 'incomplete' | 'review';
	reviewed_tests?: HistoricalTest[];
	failed?: HistoricalTest[];
	missing?: HistoricalTest[];
	workflow?: 'passed' | 'cancelled';
	paper_closes?: number;
	paper_positive?: boolean | null;
	paper_unresolved?: number;
	older_validations?: number[] | null;
	sample?: {
		slow: boolean;
		required_closes: number;
		days: number;
		required_days: number;
		sufficient: boolean;
	} | null;
}

export interface AdmissionHistory {
	version: 1;
	account_tag: string;
	network: Venue;
	observed_ms: number;
	prior_ms: number;
	current_engine: number;
	activation_allowed: false;
	strategies: ArchivedTrial[];
}

export const getAdmissionHistory = (signal: AbortSignal) =>
	fetchApi<AdmissionHistory>('/portfolio/pool/account/history', {cache: 'no-store', signal, timeoutMs: 20000});
