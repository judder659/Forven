import {describe,it,expect} from 'vitest';
import {gatesOf} from '$lib/utils/tradingDesk/gates';
import {liveNetwork} from '$lib/utils/liveDashboard';
describe('desktop status requires evidence',()=>{
	it('keeps unknown distinct from clear and failed',()=>{
		expect(gatesOf(null).every(g=>g.clear===null)).toBe(true);
		expect(gatesOf({paused:true}).filter(g=>g.clear===false)).toHaveLength(1);
		expect(gatesOf({paused:false}).filter(g=>g.clear===true)).toHaveLength(1);
	});
	it('requires both recovery flags before showing a clear check', () => {
		const status = (recovery: { active?: boolean; requires_operator?: boolean }) =>
			gatesOf({ recovery }).find(g => g.key === 'recovery')?.clear;
		expect(status({ active: false })).toBeNull();
		expect(status({ requires_operator: true })).toBe(false);
		expect(status({ active: false, requires_operator: false })).toBe(true);
	});
	it('rejects conflicting account and recovery networks',()=>{
		expect(liveNetwork({account:{network:'testnet'},recovery:{network:'mainnet'}})).toBeNull();
	});
});

import { accountPolicy, exchangeEquity, orderLimits, walletMargin, resettableHalt } from '$lib/utils/tradingDesk/gates';
import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';

const now = Date.parse('2026-12-13T12:00:00Z');
const dashboard: ForvenDashboardResponse = {
	trading_allowed: true, paused: false,
	risk: { kill_switch_active: false, daily_loss_halt: false },
	recovery: { active: false, requires_operator: false, network: 'testnet' },
	circuit_breakers: { hl_price: 'closed', hl_trade: 'closed', hl_account: 'closed' },
	account: { accountValue: 500, network: 'testnet', source: 'exchange', synced_at: new Date(now).toISOString() }
};
const risk: ForvenRiskStatus = {
	kill_switch_active: false, daily_loss_halt: false, system_paused: false, recovery_active: false, recovery_requires_operator: false,
	limits: { max_drawdown: 0.25, daily_loss_limit: 0.02 },
	portfolio_budget_live: {
		limits_pct: { live_hard_max_per_trade_risk_pct: 1, live_hard_max_order_notional_pct: 50 },
		equity_available: true, total_open_risk_usd: 0, total_open_risk_limit_usd: 25
	}
};

describe('exchange evidence', () => {
	it.each(['exchange', 'books_only', 'books_aggregate'])('accepts a current %s snapshot', source => {
		expect(exchangeEquity({ ...dashboard, account: { ...dashboard.account, source } }, now)).toBe(500);
	});
	it('never treats a synthetic balance or a stale response as exchange capital', () => {
		for (const change of [{source:'paper'}, {source:undefined}, {synced_at:'bad'}, {network:null},
			{network:'mainnet'}, {accountValue:Infinity}, {accountValue:-4}, {accountValue:true}]) {
			expect(exchangeEquity({ ...dashboard, account: { ...dashboard.account, ...change } } as ForvenDashboardResponse, now)).toBeNull();
		}
		expect(exchangeEquity(dashboard, now + 301_000)).toBeNull();
		expect(exchangeEquity(dashboard, now - 90_000)).toBeNull();
		expect(exchangeEquity({ ...dashboard, account: { ...dashboard.account, accountValue: 0 } }, now)).toBe(0);
	});
	it('requires explicit agreement and reports a known halt even if another source failed', () => {
		expect(accountPolicy(dashboard, risk)).toBe(true);
		expect(accountPolicy(dashboard, null)).toBeNull();
		expect(accountPolicy(null, { kill_switch_active: true })).toBe(false);
		expect(accountPolicy({ ...dashboard, paused: true }, null)).toBe(false);
		expect(accountPolicy(dashboard, { ...risk, system_paused: undefined })).toBeNull();
		expect(accountPolicy(dashboard, { ...risk, recovery_network: 'mainnet' })).toBeNull();
		expect(accountPolicy(dashboard, { ...risk, recovery_requires_operator: true })).toBe(false);
		expect(accountPolicy({ ...dashboard, circuit_breakers: { hl_trade: 'invalid' } }, risk)).toBeNull();
	});
	it('refuses cached balances even with a recent timestamp and otherwise healthy checks', () => {
		const cached = { ...dashboard, account: { ...dashboard.account, degraded: true, withdrawable: 100 } };
		expect(accountPolicy(cached, risk)).toBeNull();
		expect(accountPolicy(cached, { ...risk, kill_switch_active: true })).toBe(false);
		expect(exchangeEquity(cached, now)).toBeNull();
		expect(walletMargin(cached, risk, 'long')).toBeNull();
		expect(liveNetwork({ ...cached, account: { ...cached.account, network: null } })).toBeNull();
	});
	it('does not substitute hard caps or accept partial and invalid limits', () => {
		expect(orderLimits(risk)?.openRiskUsed).toBe(0);
		expect(orderLimits({ ...risk, limits: {} })).toBeUndefined();
		for (const change of [{equity_available: undefined}, {total_open_risk_usd: -1}, {total_open_risk_limit_usd: Infinity}, {limits_pct: {}}]) {
			expect(orderLimits({ ...risk, portfolio_budget_live: { ...risk.portfolio_budget_live, ...change } })).toBeUndefined();
		}
	});
});

describe('wallet and recovery evidence', () => {
	it('distinguishes a resettable halt from a provider outage or reconciliation', () => {
		expect(resettableHalt({ circuit_breakers: { hl_price: 'open' } }, risk)).toBe(false);
		expect(resettableHalt(dashboard, { recovery_active: true })).toBe(false);
		expect(resettableHalt({ paused: true }, null)).toBe(true);
		expect(resettableHalt(null, { daily_loss_halt: true })).toBe(true);
		expect(accountPolicy(dashboard, { ...risk, recovery_requires_operator: undefined })).toBeNull();
	});
	it('never borrows another book or the main wallet to fill in missing capacity', () => {
		const main = { account: { source: 'exchange', withdrawable: 90 } };
		const books = { account: { source: 'books_only', withdrawable: 90 } };
		const state = { portfolio_budget_live: { per_book: { long: { limit_usd: 50, margin_usd: 30 } } } };
		expect(walletMargin(main, state, 'long')).toBe(90);
		expect(walletMargin(books, state, 'long')).toBe(20);
		expect(walletMargin(books, state, 'short')).toBeNull();
		state.portfolio_budget_live.per_book.long.margin_usd = -1;
		expect(walletMargin(books, state, 'long')).toBeNull();
	});
});

import { deskReviewScope } from '$lib/utils/tradingDesk/gates';

describe('account identity at review', () => {
	it('requires a shared wallet fingerprint even with unchanged network and equity', () => {
		const a = 'a'.repeat(64);
		const b = 'b'.repeat(64);
		const withScope = (account_scope: string) => ({ ...dashboard, account: { ...dashboard.account, account_scope } });
		expect(deskReviewScope('live', withScope(a), a)).toBe(a);
		expect(deskReviewScope('live', withScope(a), b)).toBeNull();
		expect(deskReviewScope('live', withScope(b), a)).toBeNull();
		expect(deskReviewScope('live', withScope(b), b)).toBe(b);
		expect(deskReviewScope('live', withScope('bad'), 'bad')).toBeNull();
		expect(deskReviewScope('live', dashboard, undefined)).toBeNull();
		expect(deskReviewScope('paper', null, undefined)).toBe('paper');
	});
});
