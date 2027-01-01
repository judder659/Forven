import { describe, expect, it } from 'vitest';
import { accountReadings, activity, breakerHealth, distribution, paperPositionRows, riskLink, scopedPositions, sectionFor, signedExposure, signedReadings } from '../lib/components/risk/overview';
import { snapshot } from './pilotFixture';

const dashboard = { account: { accountValue: 950 } };
const risk = {
	daily_start_equity: 1000, high_water_mark: 1100, current_per_trade_risk: .01,
	portfolio: { total_net_risk: .02 }, portfolio_paper: {total_net_risk:.9},
	limits: { daily_loss_limit:.1, max_drawdown:.2, portfolio_budget:.04, max_risk_per_trade:.02 }
};

describe('risk overview', () => {
	it('measures daily loss and drawdown from their own anchors and never adds paper risk', () => {
		const rows = accountReadings(dashboard,risk);
		expect(rows.map(r => [r.used, r.limit])).toEqual([[50,100],[150,220],[19,38],[9.5,19]]);
		expect(accountReadings({ account:{ accountValue:1200 } }, risk)[0].used).toBe(0);
	});

	it('does not manufacture a missing balance, limit, or position risk', () => {
		expect(accountReadings({account:{degraded:true,accountValue:950}},risk)).toEqual([]);
		expect(accountReadings(dashboard,{...risk, limits:{}})).toEqual([]);
		expect(accountReadings(dashboard,{...risk, daily_start_equity:0})).toEqual([]);
		expect(accountReadings(dashboard,{...risk, current_per_trade_risk:NaN})).toEqual([]);
		expect(distribution([{asset:'BTC',risk:5},{asset:'ETH',risk:null}])).toEqual([]);
	});

	it('uses configured shared loss and trade caps and refuses missing stress', () => {
		const budget = { allocator:'pool' as const,equity_usd:1000,positions:[{risk_usd:6},{risk_usd:3}],
			shared_pool:{active:true,max_trade_risk_pct:1.2,max_total_risk_pct:3,normal_risk_used_usd:14} };
		const rows = accountReadings(dashboard,{...risk,portfolio_budget_live:budget});
		expect(rows.slice(2).map(r=>[r.used,r.limit])).toEqual([[14,30],[6,12]]);
		expect(accountReadings(dashboard,{...risk,portfolio_budget_live:{...budget,shared_pool:{...budget.shared_pool,normal_risk_used_usd:null}}})).toEqual([]);
		const signed = snapshot(Date.now()).current!;
		expect(signedReadings({...signed,max_loss:'18'})[0].limit).toBe(18);
	});

	it('keeps exchange quantities separate from the strategy ledger', () => {
		const view = snapshot(Date.now()).current!;
		expect(signedExposure(view)).toBe('Net zero at exchange · Strategy positions remain open');
		const empty = { ...view, legs: [] };
		expect(signedExposure(empty)).toBe('Net zero at exchange · No open strategy positions');
		expect(signedExposure({ ...empty, markets: [{ ...view.markets[0], venue: '0.003' }] })).toBe('Open exchange exposure');
		for (const stale of [
			{ ...empty, observation_ms: view.at_ms - 60_000 },
			{ ...empty, blockers: ['account_observation_stale'] },
			{ ...empty, markets: [{ ...view.markets[0], venue: null }] },
		]) expect(signedExposure(stale)).toBe('Exchange exposure unknown');
	});

	it('aggregates both directions without cancelling open stop risk', () => {
		const positions = scopedPositions('live',{ positions:[
			{asset:'BTC',direction:'long',risk_usd:10},{asset:'BTC',direction:'short',risk_usd:15},
			{asset:'ETH',direction:'long',risk_usd:75}
		]},null);
		expect(distribution(positions!).map(s=>[s.asset,s.share,s.offset])).toEqual([['ETH',.75,0],['BTC',.25,.75]]);
		expect(scopedPositions('paper',{positions:[{asset:'BTC'}]},null)).toBeNull();
	});

	it('accepts both paper execution engines and rejects incomplete or mixed-scope positions', () => {
		const paper = { id: 'P1', execution_type: 'paper', asset: 'BTC' };
		const challenger = { id: 'P2', execution_type: 'paper_challenger', asset: 'ETH' };
		const trades = [paper, challenger];
		expect(scopedPositions('paper', null, paperPositionRows({ trades, total: 2 }))?.map(row => row.asset)).toEqual(['BTC', 'ETH']);
		expect(paperPositionRows({ trades, total: 3 })).toBeNull();
		expect(paperPositionRows({ trades: [paper, { ...challenger, execution_type: 'live' }], total: 2 })).toBeNull();
	});

	it('keeps global stops visible in both scopes and liquidity checks in live only', () => {
		const source = { kill_switch_active:true,kill_switch_triggered_at:'2026-01-01T00:00:00Z',
			liquidity_guard_live:{recent_decisions:[{checked_at:1,asset:'BTC',allowed:false}]} };
		expect(activity('paper',source,null).map(e=>e.kind)).toEqual(['halt']);
		expect(activity('paper',source,null)[0].description).toContain('Paper strategies have separate controls');
		expect(activity('live',source,null).map(e=>e.kind)).toEqual(['halt','warning']);
	});

	it('resolves bookmarked portfolio, guard and exposure URLs', () => {
		const section = (suffix: string) => sectionFor(new URL('http://localhost/risk'+suffix));
		for (const url of ['#correlations','#budget','?portfolio=pool#pool-paper','?portfolio=replay']) expect(section(url)).toBe('exposure');
		for (const url of ['#liquidity','#limits']) expect(section(url)).toBe('safeguards');
		expect(section('?section=bad')).toBe('overview');
		expect(riskLink('live','exposure','BTC/USDT')).toBe('/risk?scope=live&section=exposure&asset=BTC%2FUSDT');
	});

	it('maps internal circuit breaker states to plain-English health labels', () => {
		expect(breakerHealth('closed')).toEqual({ text: 'Healthy', tone: 'ok' });
		expect(breakerHealth('half_open')).toEqual({ text: 'Recovering', tone: 'warn' });
		expect(breakerHealth('open')).toEqual({ text: 'Interrupted', tone: 'bad' });
	});
});
