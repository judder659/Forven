import type { ForvenDashboardResponse, ForvenRiskStatus, ForvenTrade, ForvenTradesPage } from '$lib/api';
import type { PilotView } from '$lib/api/pool';

export type Scope = 'paper' | 'live';
export type Section = 'overview' | 'exposure' | 'safeguards' | 'activity';
export type Budget = NonNullable<ForvenRiskStatus['portfolio_budget_live']>;

export function sectionFor(url: URL): Section {
	if (['#limits', '#liquidity', '#netting', '#regime'].includes(url.hash)) return 'safeguards';
	if (url.searchParams.has('portfolio') || ['#portfolio', '#budget', '#correlations'].includes(url.hash)) return 'exposure';
	const section = url.searchParams.get('section');
	return section === 'exposure' || section === 'safeguards' || section === 'activity' ? section : 'overview';
}

export function riskLink(scope: Scope, section: Section, asset?: string): string {
	const search = new URLSearchParams({ scope });
	if (section !== 'overview') search.set('section', section);
	if (asset) search.set('asset', asset);
	return '/risk?' + search.toString();
}

export const amount = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n) && n >= 0;
const positive = (n: unknown): n is number => amount(n) && n > 0;
export const percent = (n: number) => Number((n * 100).toFixed(2)) + '%';

export function configuredCaps(risk: ForvenRiskStatus | null): [string, number][] {
	const limits = risk?.limits;
	if (!positive(limits?.daily_loss_limit) || !positive(limits.max_drawdown) ||
		!positive(limits.portfolio_budget) || !positive(limits.max_risk_per_trade)) return [];
	return [
		['Daily Loss Limit', limits.daily_loss_limit], ['Drawdown limit', limits.max_drawdown],
		['Portfolio budget', limits.portfolio_budget], ['Per-trade limit', limits.max_risk_per_trade]
	];
}

export interface Reading {
	name: string;
	used: number;
	limit: number;
	basis: number;
	explanation: string;
}

// All readings use dollars internally. A missing basis or cap is unknown, never zero.
// Paper strategies have separate balances and are never included in these limits.
export function accountReadings(d: ForvenDashboardResponse | null, r: ForvenRiskStatus | null): Reading[] {
	if (!d || d.account?.degraded || !r) return [];
	const equity = d.account?.accountValue ?? d.daily_risk?.current_equity;
	const start = r.daily_start_equity ?? d.daily_risk?.start_equity;
	const peak = r.high_water_mark ?? d.risk?.high_water_mark;
	const limits = r.limits;
	if (!amount(equity) || !positive(start) || !positive(peak) ||
		!positive(limits?.daily_loss_limit) || !positive(limits.max_drawdown)) return [];

	const budget = r.portfolio_budget_live;
	const pool = budget?.shared_pool;
	const pooled = budget?.allocator === 'pool' || pool?.active;
	const basis = pooled ? budget?.equity_usd : equity;
	if (!positive(basis)) return [];
	let portfolio = r.portfolio?.total_net_risk;
	let largest = r.current_per_trade_risk;
	let portfolioCap = limits.portfolio_budget;
	let tradeCap = limits.max_risk_per_trade;
	if (pooled) {
		const stress = pool?.normal_risk_used_usd ?? pool?.total_risk_used_usd;
		const positions = budget?.positions;
		const totalPct = pool?.max_total_risk_pct ?? budget?.limits_pct?.live_max_total_open_risk_pct;
		if (budget?.available === false || !amount(stress) || !positive(totalPct) ||
			!positive(pool?.max_trade_risk_pct) || !positions || positions.some(p => !amount(p.risk_usd))) return [];
		portfolio = stress / basis;
		largest = Math.max(0, ...positions.map(p => Number(p.risk_usd))) / basis;
		portfolioCap = totalPct / 100;
		tradeCap = pool.max_trade_risk_pct / 100;
	}
	if (!amount(portfolio) || !amount(largest) || !positive(portfolioCap) || !positive(tradeCap)) return [];
	return [
		{ name: 'Daily loss', used: Math.max(0, start - equity), limit: start * limits.daily_loss_limit, basis: start,
			explanation: 'Automatically pauses new trades for the day if your balance drops this far below today’s starting balance.' },
		{ name: 'Drawdown', used: Math.max(0, peak - equity), limit: peak * limits.max_drawdown, basis: peak,
			explanation: 'Hard safety floor measured from your highest recorded account balance to protect long-term capital.' },
		{ name: pooled ? 'Stressed loss' : 'Portfolio risk', used: portfolio * basis, limit: portfolioCap * basis, basis,
			explanation: pooled ? 'Projected loss across open positions including gaps, slippage and fees.' :
				'Combined net risk across correlated groups, relative to account equity. Position stop risk is tracked separately in the live budget.' },
		{ name: 'Largest trade', used: largest * basis, limit: tradeCap * basis, basis,
			explanation: 'Caps how much any single open live trade can risk relative to your account.' },
	];
}

// The server expires the signed view at the observation deadline. A strategy
// ledger can still exist when the exchange reading is unknown or net zero.
export function signedExposure(view: PilotView | null): string {
	if (!view || !view.observation_ms || view.observation_kind === 'unobserved'
		|| view.observation_ms > view.at_ms || view.at_ms - view.observation_ms >= 60_000
		|| view.blockers.includes('account_observation_stale') || !view.markets.length
		|| view.markets.some(m => m.venue === null || !Number.isFinite(Number(m.venue)))) {
		return 'Exchange exposure unknown';
	}
	if (view.markets.some(m => Number(m.venue) !== 0)) return 'Open exchange exposure';
	return view.legs.length ? 'Net zero at exchange · Strategy positions remain open'
		: 'Net zero at exchange · No open strategy positions';
}

export function signedReadings(v: PilotView): Reading[] {
	const checks = [
		['pool_stress', 'Loss under stress', 'Projected loss under stress compared with the approved loss cap.'],
		['margin', 'Margin reserved', 'Collateral currently reserved by the shared account.'],
		['daily_room', 'Daily loss room', 'Projected loss compared with the remaining daily allowance.'],
		['drawdown_room', 'Drawdown room', 'Projected loss compared with the remaining drawdown allowance.']
	];
	return checks.flatMap(([key, name, explanation]) => {
		const check = v.checks.find(item => item.name === key);
		if (!check) return [];
		const used = Number(check.used);
		const limit = key === 'pool_stress' ? Math.min(Number(check.limit), Number(v.max_loss)) : Number(check.limit);
		return amount(used) && amount(limit) ? [{ name, used, limit, basis: Number(v.equity), explanation }] : [];
	});
}

export interface Position {
	asset: string;
	strategy?: string;
	side?: string;
	risk?: number | null;
	size?: number;
	stop?: number | null;
	book?: string;
}

export function paperPositionRows(result: Pick<ForvenTradesPage, 'trades' | 'total'>): ForvenTrade[] | null {
	return result.total === result.trades.length && result.trades.every(trade =>
		['paper', 'paper_challenger'].includes(String(trade.execution_type).toLowerCase())
	) ? result.trades : null;
}

export function scopedPositions(scope: Scope, budget: Budget | null, paper: ForvenTrade[] | null): Position[] | null {
	if (scope === 'paper') return paper?.map(p => ({
		asset: p.asset || p.symbol?.split('/')[0] || '', strategy: p.strategy_id || p.strategy_name,
		side: p.direction, risk: p.risk_pct
	})) ?? null;
	return budget?.positions?.map(p => ({
		asset: p.asset ?? '', strategy: p.strategy_id, side: p.direction, risk: p.risk_usd,
		size: p.notional_usd, stop: p.stop_price, book: p.book
	})) ?? null;
}

export interface AssetSlice {
	asset: string;
	risk: number;
	share: number;
	offset: number;
	color: string;
}

export function distribution(rows: { asset: string; risk?: number | null }[]): AssetSlice[] {
	const sums = new Map<string, number>();
	for (const row of rows) {
		if (!row.asset || !amount(row.risk)) return [];
		sums.set(row.asset, (sums.get(row.asset) ?? 0) + row.risk);
	}
	const colors = ['#709cff', '#2dd4bf', '#ffb246', '#af93ff', '#f78baf', '#61d1fd'];
	const total = [...sums.values()].reduce((a, b) => a + b, 0);
	let offset = 0;
	return [...sums].filter(([, risk]) => risk > 0).sort((a, b) => b[1] - a[1]).map(([asset, risk], i) => {
		const share = risk / total;
		const color = colors[i] ?? 'hsl(' + ((i * 137) % 360) + ' 65% 68%)';
		const slice = { asset, risk, share, offset, color };
		offset += share;
		return slice;
	});
}

export function breakerHealth(state?: string): { text: string; tone: 'ok' | 'warn' | 'bad' | 'muted' } {
	const s = (state ?? '').toLowerCase();
	if (s === 'closed') return { text: 'Healthy', tone: 'ok' };
	if (s === 'half_open' || s === 'half-open' || s === 'degraded' || s === 'warning') {
		return { text: 'Recovering', tone: 'warn' };
	}
	if (s === 'open' || s === 'tripped' || s === 'error') return { text: 'Interrupted', tone: 'bad' };
	return { text: state || 'Unknown', tone: 'muted' };
}

export interface RiskEvent {
	time: number;
	name: string;
	description: string;
	target?: 'liquidity' | 'limits' | 'regime';
	kind: 'check' | 'warning' | 'eye' | 'trend' | 'halt';
}

export function activity(scope: Scope, risk: ForvenRiskStatus | null, signed: PilotView | null): RiskEvent[] {
	const entries: RiskEvent[] = [];
	if (signed && scope === 'live') {
		for (const a of signed.activity) {
			entries.push({ time: a.at_ms, name: a.asset + ' · ' + a.kind,
				description: a.strategies.join(', ') || 'Unassigned', kind: a.kind === 'suspense' ? 'warning' : 'trend' });
		}
		for (const d of signed.choices) {
			entries.push({ time: d.at_ms, name: d.strategy + ' · ' + d.decision,
				description: d.reasons.join(' · ').replaceAll('_', ' ') || d.side, kind: 'eye' });
		}
	} else if (risk) {
		if (risk.kill_switch_active && risk.kill_switch_triggered_at) {
			entries.push({ time: Date.parse(risk.kill_switch_triggered_at), name: 'Live kill switch triggered',
				description: 'Blocks new live entries. Paper strategies have separate controls.', kind: 'halt', target: 'limits' });
		}
		if (scope === 'live') {
			for (const d of risk.liquidity_guard_live?.recent_decisions ?? []) {
				const verb = d.allowed === true ? 'Allowed' : d.allowed === false ? 'Blocked' : 'Checked';
				const side = d.side ? ` ${d.side}` : '';
				entries.push({
					time: Number(d.checked_at) * 1000,
					name: `${verb} ${d.asset}${side} — order book check`,
					description: d.reason || 'Liquidity check',
					target: 'liquidity',
					kind: d.allowed ? 'check' : 'warning'
				});
			}
		}
		for (const e of risk.regime_gate?.events ?? []) {
			if (((e.execution_type ?? 'paper') === 'paper') !== (scope === 'paper')) continue;
			const verb = e.decision === 'blocked' ? 'Blocked' : 'Flagged';
			entries.push({
				time: Date.parse(e.ts),
				name: `${verb} ${e.asset} ${e.direction || ''} — ${String(e.regime || 'market').replaceAll('_', ' ')}`.trim(),
				description: [e.strategy_id, e.mode === 'observe' ? 'Watch mode only' : e.mode].filter(Boolean).join(' · '),
				target: 'regime',
				kind: 'eye'
			});
		}
	}
	return entries.sort((a, b) => (b.time || 0) - (a.time || 0));
}
