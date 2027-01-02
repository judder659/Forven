import { liveNetwork } from '../liveDashboard';
import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';

export interface Gate {
	key: string;
	name: string;
	clear: boolean | null;
	value: string;
}

export function gatesOf(d: ForvenDashboardResponse | null | undefined): Gate[] {
	function flag(key: string, name: string, blocked: unknown, on: string, off: string): Gate {
		if (typeof blocked !== 'boolean') return { key, name, clear: null, value: 'unknown' };
		return { key, name, clear: !blocked, value: blocked ? on : off };
	}
	function breaker(key: 'hl_price' | 'hl_trade' | 'hl_account', name: string): Gate {
		const raw = d?.circuit_breakers?.[key];
		const state = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
		const value = ['closed', 'open', 'half_open'].includes(state) ? state : 'unknown';
		return { key, name, value, clear: value === 'unknown' ? null : value === 'closed' };
	}
	const recovery = d?.recovery;
	const recoveryBlocked = recovery?.active === true || recovery?.requires_operator === true
		? true : recovery?.active === false && recovery.requires_operator === false ? false : null;
	return [
		flag('system', 'System running', d?.paused, 'paused', 'running'),
		flag('kill', 'Kill switch', d?.risk?.kill_switch_active, 'active', 'off'),
		flag('daily', 'Daily loss halt', d?.risk?.daily_loss_halt, 'halted', 'clear'),
		flag('recovery', 'Recovery', recoveryBlocked, 'pending', 'idle'),
		breaker('hl_price', 'Exchange prices API'),
		breaker('hl_trade', 'Exchange trading API'),
		breaker('hl_account', 'Exchange account API'),
	];
}

export function blockingGates(dashboard: ForvenDashboardResponse | null | undefined): Gate[] {
	return gatesOf(dashboard).filter((gate) => gate.clear !== true);
}

/** A known stop takes precedence over incomplete status from the other endpoint. */
export function accountPolicy(dashboard: ForvenDashboardResponse | null, risk: ForvenRiskStatus | null): boolean | null {
	const gates = gatesOf(dashboard);
	const stops = [risk?.system_paused, risk?.recovery_active, risk?.kill_switch_active, risk?.daily_loss_halt, risk?.recovery_requires_operator];
	if (dashboard?.trading_allowed === false || gates.some(g => g.clear === false)
		|| stops.includes(true)) return false;
	const network = liveNetwork(dashboard);
	if (dashboard?.account?.degraded || !network || (risk?.recovery_network != null && risk.recovery_network !== network)
		|| dashboard?.trading_allowed !== true || gates.some(g => g.clear === null)
		|| stops.some(flag => flag !== false)) return null;
	return true;
}

/** Match the five-minute book-equity freshness window used by the risk engine. */
export const WALLET_MAX_AGE_MS = 300_000;

export function exchangeEquity(dashboard: ForvenDashboardResponse | null, now: number): number | null {
	const account = dashboard?.account;
	if (!account || account.degraded || !liveNetwork(dashboard) || !account.network
		|| !['exchange', 'books_only', 'books_aggregate'].includes(account.source ?? '')) return null;
	const age = now - Date.parse(account.synced_at ?? '');
	if (!Number.isFinite(age) || age < -5_000 || age > WALLET_MAX_AGE_MS) return null;
	const equity = account.accountValue;
	return typeof equity === 'number' && Number.isFinite(equity) && equity >= 0 ? equity : null;
}

export function orderLimits(risk: ForvenRiskStatus | null) {
	const budget = risk?.portfolio_budget_live;
	const perTradeRiskPct = budget?.limits_pct?.live_hard_max_per_trade_risk_pct;
	const orderNotionalPct = budget?.limits_pct?.live_hard_max_order_notional_pct;
	const openRiskUsed = budget?.total_open_risk_usd;
	const openRiskLimit = budget?.total_open_risk_limit_usd;
	const positive = (value: unknown): value is number =>
		typeof value === 'number' && Number.isFinite(value) && value > 0;
	if (budget?.available === false || !positive(perTradeRiskPct) || !positive(orderNotionalPct) || !positive(openRiskLimit)
		|| !positive(risk?.limits?.daily_loss_limit) || !positive(risk?.limits?.max_drawdown)
		|| typeof openRiskUsed !== 'number' || !Number.isFinite(openRiskUsed) || openRiskUsed < 0
		|| budget?.equity_available !== true) return undefined;
	return { perTradeRiskPct, orderNotionalPct, openRiskUsed, openRiskLimit };
}

/** Reset only clears a system pause, kill switch or daily loss halt. */
export function resettableHalt(d: ForvenDashboardResponse | null, r: ForvenRiskStatus | null): boolean {
	return [d?.paused, d?.risk?.kill_switch_active, d?.risk?.daily_loss_halt,
		r?.system_paused, r?.kill_switch_active, r?.daily_loss_halt].includes(true);
}

/** Only use the capacity of the wallet that will actually receive the order. */
export function walletMargin(d: ForvenDashboardResponse | null, risk: ForvenRiskStatus | null,
	side: 'long' | 'short'): number | null {
	const account = d?.account;
	if (account?.degraded) return null;
	if (account?.source === 'exchange') {
		const amount = account.withdrawable;
		return typeof amount === 'number' && Number.isFinite(amount) && amount >= 0 ? amount : null;
	}
	if (account?.source !== 'books_only' && account?.source !== 'books_aggregate') return null;
	const book = risk?.portfolio_budget_live?.per_book?.[side];
	const limit = book?.limit_usd;
	const used = book?.margin_usd;
	if (typeof limit !== 'number' || !Number.isFinite(limit) || limit < 0
		|| typeof used !== 'number' || !Number.isFinite(used) || used < 0) return null;
	return Math.max(0, limit - used);
}

/** The session list and dashboard refresh independently. Never mix two accounts. */
export function deskReviewScope(mode: 'live' | 'paper', dashboard: ForvenDashboardResponse | null,
	sessionScope: string | null | undefined): string | null {
	if (mode === 'paper') return 'paper';
	const scope = dashboard?.account?.account_scope;
	return typeof scope === 'string' && /^[a-f0-9]{64}$/.test(scope) && scope === sessionScope
		? scope : null;
}
