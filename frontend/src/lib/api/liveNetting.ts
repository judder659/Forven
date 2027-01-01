// Live netting engine (forven/live_netting.py): many live strategies share one
// exchange position per coin. Status, the switch, its settings and the
// operator's tools for a coin whose books and exchange position differ.
import { fetchApi } from './core';

// Typed to turn the engine OFF (back to one live strategy per coin). On needs no phrase.
export const NETTING_OFF_PHRASE = 'ONE PER COIN';

export interface NettingTrade {
	trade_id: string;
	strategy_id: string;
	side: number;
	size: number;
	entry_price: number | null;
	stop_price: number | null;
	target_price: number | null;
	opened_at: string | null;
	/** Share of one slot this trade takes: 1 at full size, 0.25 or 0.5 on probation. */
	slot_share?: number;
}

export interface NettingDisasterStop {
	observed_trigger?: string | null;
	oid: string | null;
	direction: string;
	size: number;
	price: number;
	placed_at: string | null;
	error: string | null;
}

export interface NettingMismatch {
	book_units: number;
	exchange_units: number;
	seen: number;
	first_seen: string | null;
	confirmed: boolean;
	note: string | null;
}

export interface NettingCoin {
	coin: string;
	book_units: number;
	exchange_units: number | null;
	long_units: number;
	short_units: number;
	disaster_stop: NettingDisasterStop | null;
	mismatch: NettingMismatch | null;
	trades: NettingTrade[];
}

export interface NettingSlots {
	history_review?: {
		intervals: number;
		live_intervals: number;
		other_market_paper: number;
		without_other_markets: number | null;
	} | null;
	slots: number;
	slots_wanted: number | null;
	slots_capital_cap: number | null;
	capital_bound: boolean | null;
	slot_usd: number;
	override?: boolean;
	slots_calculated?: number;
	cohort_size: number | null;
	smallest_size_pct: number | null;
	equity_usd: number | null;
	computed_at: string | null;
	in_use: number;
}

export interface SharedPoolCoinStress {
	legs: number;
	long_notional_usd: number;
	short_notional_usd: number;
	has_opposing_legs: boolean;
	forward_risk_usd: number;
	outage_stress_usd: number;
	adverse_stop_stress_usd: number;
}

export interface SharedPoolSnapshot {
	allocator: 'slots' | 'compare' | 'pool';
	active: boolean;
	sizing_share_pct: number;
	sizing_anchor_usd: number;
	sizing_max_share_pct: number;
	sizing_basis_usd: number | null;
	min_order_usd: number;
	exit_min_usd: number;
	max_trade_risk_pct: number;
	max_coin_risk_pct: number;
	max_outage_coin_risk_pct: number;
	max_total_risk_pct: number;
	max_emergency_risk_pct?: number;
	total_risk_limit_usd: number | null;
	emergency_risk_limit_usd?: number | null;
	coin_risk_limit_usd: number | null;
	outage_coin_risk_limit_usd: number | null;
	total_risk_used_usd: number | null;
	normal_risk_used_usd?: number | null;
	normal_room_usd?: number | null;
	emergency_risk_used_usd?: number | null;
	emergency_room_usd?: number | null;
	typical_trade_risk_usd: number | null;
	estimated_room_trades: number | null;
	outage_stress_usd?: number | null;
	adverse_stop_stress_usd?: number | null;
	adverse_stop_slip_pct?: number | null;
	sender?: 'scanner' | 'dedicated';
	gap_pct?: number;
	stress_error?: string | null;
	stress_room_usd?: number | null;
	limiting_budget?: string | null;
	remaining_cost_bps?: number;
	decisions?: Array<{
	    trade_id: string; strategy_id: string; asset: string; state: string; signal_expired: boolean;
	    signal_to_ack_s: number | null; send_to_stop_s: number | null; reference_bps: number | null;
	    signal_ms: number | null; submitted_ms: number | null; observed_ms: number | null;
	    received_ms: number | null; closed_ms: number | null; refused_ms: number | null;
	}> | null;
	per_coin_stress?: Record<string, SharedPoolCoinStress>;
}

export interface NettingStatus {
	enabled: boolean;
	active: boolean;
	books_on: boolean;
	allocator?: 'slots' | 'compare' | 'pool';
	shared_pool?: SharedPoolSnapshot | null;
	/** Snapshot of the scanner's restrictions. Presence or absence never authorizes orders. */
	entry_holds?: {
		scanned_at: string;
		stale: boolean;
		cohort_size: number;
		strategies: {
			strategy_id: string;
			engine_changed: boolean;
			protective_stop_missing?: boolean;
			has_position: boolean;
		}[];
	} | null;
	settings: {
		live_netting_enabled: boolean;
		live_netting_slot_coverage_pct: number;
		live_netting_disaster_gap_pct: number;
		live_netting_slots_override: number;
	};
	coins: NettingCoin[];
	slots: NettingSlots | null;
	last_sweep_at?: string | null;
	error?: string;
}

export type NettingResolveAction = 'trade_to_books' | 'close_books';

// The backend can return a partial status with HTTP 200 during recovery.
// An empty coin list in that response is not proof that the account is flat.
function verifiedStatus(status: NettingStatus): NettingStatus {
	if (!status || status.error != null || typeof status.active !== 'boolean'
		|| typeof status.enabled !== 'boolean' || !status.settings || !Array.isArray(status.coins)) {
		throw new Error(status?.error || 'Live netting status is incomplete.');
	}
	return status;
}

export async function getLiveNetting(): Promise<NettingStatus> {
	return verifiedStatus(await fetchApi<NettingStatus>('/api/live/netting'));
}

export async function setLiveNetting(enabled: boolean, confirm?: string): Promise<NettingStatus> {
	const status = verifiedStatus(await fetchApi<NettingStatus>('/api/live/netting', {
		method: 'POST',
		body: JSON.stringify({ enabled, confirm: confirm ?? null })
	}));
	if (status.enabled !== enabled) throw new Error('Netting change unconfirmed. Refresh before retrying.');
	return status;
}

export async function updateLiveNettingSettings(changes: {
	slots_override?: number;
	slot_coverage_pct?: number;
	disaster_gap_pct?: number;
}): Promise<NettingStatus> {
	const status = verifiedStatus(await fetchApi<NettingStatus>('/api/live/netting/settings', {
		method: 'POST',
		body: JSON.stringify(changes)
	}));
	if (changes.slots_override != null && status.settings.live_netting_slots_override !== changes.slots_override) {
		throw new Error('Slot count unconfirmed. Refresh before retrying.');
	}
	return status;
}

export function checkLiveNetting(): Promise<NettingStatus> {
	return fetchApi<NettingStatus>('/api/live/netting/check', { method: 'POST' }).then(verifiedStatus);
}

export function retireOffsettingLegs(
	coin: string,
	confirm: string,
	reason?: string,
	markPrice?: number | null
): Promise<NettingStatus & { result: Record<string, unknown> }> {
	return fetchApi<NettingStatus & { result: Record<string, unknown> }>('/api/live/netting/retire-offsetting', {
		method: 'POST',
		body: JSON.stringify({
			coin,
			confirm,
			reason: reason ?? 'Emergency zero-net ledger retirement',
			mark_price: markPrice ?? null
		})
	});
}

export function updateSharedPoolSettings(changes: {
	sizing_share_pct?: number;
	sizing_anchor_usd?: number;
	max_total_risk_pct?: number;
	max_emergency_risk_pct?: number;
	max_coin_risk_pct?: number;
	max_outage_coin_risk_pct?: number;
}): Promise<NettingStatus & { updated: Record<string, number> }> {
	return fetchApi<NettingStatus & { updated: Record<string, number> }>('/api/live/netting/pool-settings', {
		method: 'POST',
		body: JSON.stringify(changes)
	});
}

export function resolveLiveNetting(coin: string, action: NettingResolveAction): Promise<NettingStatus> {
	return fetchApi<NettingStatus>('/api/live/netting/resolve', {
		method: 'POST',
		body: JSON.stringify({ coin, action })
	}).then(verifiedStatus);
}
