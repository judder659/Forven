import { readable } from 'svelte/store';
import { getExchangeAccount, type AccountRead, type Venue, type UpgradeRead } from '$lib/api/exchangeAccount';

const timestamp = (value: number) => Number.isSafeInteger(value) && value > 0;
const text = (s: string) => typeof s === 'string' && s.length > 0 && s.length <= 32;
const numeric = (n: string) => typeof n === 'string' && /^-?\d+(\.\d+)?$/.test(n) && Number.isFinite(Number(n));
const amount = (n: string) => numeric(n) && Number(n) >= 0;
const positive = (n: string) => numeric(n) && Number(n) > 0;

export function validAccount(r: AccountRead, network: Venue): boolean {
	return !!r && r.source === 'hyperliquid' && r.network === network && r.activation_allowed === false
		&& typeof r.account_tag === 'string' && /^[a-f0-9]{12}$/.test(r.account_tag)
		&& timestamp(r.observed_ms) && timestamp(r.as_of_ms) && r.observed_ms <= r.as_of_ms
		&& timestamp(r.valid_ms) && r.as_of_ms - r.observed_ms + r.valid_ms <= 30_000
		&& (r.cash === null || (!!r.cash && amount(r.cash.total) && amount(r.cash.hold)))
		&& (r.margin === null || amount(r.margin))
		&& (r.positions === null || (Array.isArray(r.positions) && r.positions.every(p =>
			p && text(p.asset) && ['long','short'].includes(p.side) && positive(p.units)
			&& positive(p.entry) && amount(p.value) && numeric(p.unrealized))))
		&& (r.orders === null || (Array.isArray(r.orders) && r.orders.every(o =>
			o && text(o.asset) && ['buy','sell'].includes(o.side) && positive(o.units)
			&& positive(o.limit) && (o.trigger === null || positive(o.trigger)) && typeof o.reduce_only === 'boolean')))
		&& (r.fills === null || (Array.isArray(r.fills) && r.fills.length <= 12 && r.fills.every(f =>
			f && timestamp(f.at_ms) && f.at_ms <= r.as_of_ms + 1000 && text(f.asset)
			&& text(f.direction) && positive(f.price) && positive(f.units) && numeric(f.realized) && numeric(f.fee) && text(f.token))));
}

interface ReadState {
	view: AccountRead | null;
	busy: boolean;
	issue: string;
}

const empty = (issue = '', busy = false): ReadState => ({ view: null, issue, busy });

export function observeAccount(network: Venue, fetchView = getExchangeAccount) {
	let refresh = () => {};
	const { subscribe } = readable<ReadState>(empty('', true), set => {
		if (typeof window === 'undefined') return;
		let disposed = false;
		let controller: AbortController | null = null;
		let timer: ReturnType<typeof setTimeout>;
		let expiry: ReturnType<typeof setTimeout>;
		let previous: AccountRead | null = null;
		let deadline = 0;
		let tag = '';
		let latest = 0;
		function clear(reason: string) {
			clearTimeout(expiry);
			previous = null;
			set(empty(reason));
		}
		async function poll() {
			if (disposed || controller || document.visibilityState === 'hidden') return;
			clearTimeout(timer);
			const start = performance.now();
			const active = new AbortController();
			controller = active;
			set({ view: previous, issue: '', busy: true });
			try {
				const r = await fetchView(active.signal);
				if (disposed || active.signal.aborted) return;
				if (!validAccount(r, network)) throw Error('Invalid account observation');
				if (tag && tag !== r.account_tag) {
					clear('The selected wallet changed. Reload to review the new account.');
					return;
				}
				const until = start + r.valid_ms;
				deadline = latest === r.observed_ms ? Math.min(until, deadline) : until;
				const ms = Math.floor(deadline - performance.now());
				if (r.observed_ms < latest || ms <= 0) throw Error('Expired account observation');
				tag = r.account_tag;
				latest = r.observed_ms;
				previous = r;
				clearTimeout(expiry);
				set({ view: r, issue: '', busy: false });
				expiry = setTimeout(() => clear('Account data expired. Refresh to check Hyperliquid.'), ms);
			} catch {
				if (!disposed && !active.signal.aborted) clear('Could not verify the selected Hyperliquid account. Check the wallet and connection.');
			} finally {
				if (controller === active) {
					controller = null;
					if (!disposed) timer = setTimeout(poll, 15_000);
				}
			}
		}
		function visibility() {
			controller?.abort();
			controller = null;
			clearTimeout(timer);
			clear('');
			void poll();
		}
		refresh = () => { void poll(); };
		document.addEventListener('visibilitychange', visibility);
		refresh();
		return () => {
			disposed = true;
			controller?.abort();
			clearTimeout(timer);
			clearTimeout(expiry);
			document.removeEventListener('visibilitychange', visibility);
			refresh = () => {};
		};
	});
	return { subscribe, refresh: () => refresh() };
}


function validTrialReport(u: UpgradeRead) {
	const prior=u.trial_review;
	const pct=['25','50','75','100'];
	if (u.expansion_cycles!==undefined && !timestamp(u.expansion_cycles)) return false;
	if (prior===undefined) return u.minimums.every(x=>x.levels===undefined && x.first_pct===undefined
		&& !['higher_trial','cap_exceeded'].includes(x.status));
	if (!Array.isArray(prior) || prior.length!==u.matched
		|| !prior.every(x=>x && text(x.strategy) && text(x.asset) && pct.includes(x.prior_pct)
			&& (x.cap_usd===null || positive(x.cap_usd)) && typeof x.reviewable==='boolean'
			&& (!x.reviewable || ['25','50'].includes(x.prior_pct)))) return false;
	const rows=new Map(prior.map(x=>[x.strategy,x]));
	if (rows.size!==u.matched || !pct.every(t=>prior.filter(x=>x.prior_pct===t).length===(u.tier_counts[t]??0))
		|| new Set(u.minimums.map(x=>x.strategy)).size!==u.minimums.length) return false;
	return u.minimums.every(x=>{
		const r=rows.get(x.strategy);
		if (!r || r.asset!==x.asset) return false;
		if (x.status==='unknown') return x.levels===undefined && x.first_pct===undefined;
		const levels=x.levels;
		const allowed=pct.slice(pct.indexOf(r.prior_pct));
		if (!Array.isArray(levels) || levels.length!==allowed.length
			|| !levels.every((l,i)=>l && l.pct===allowed[i] && amount(l.units) && amount(l.entry_usd)
				&& typeof l.meets_floor==='boolean' && typeof l.within_cap==='boolean'
				&& (!i || Number(l.units)>=Number(levels[i-1].units) && Number(l.entry_usd)>=Number(levels[i-1].entry_usd)))
			|| levels[0].entry_usd!==x.entry_usd || levels[0].units!==x.units) return false;
		const first=levels.find(l=>l.meets_floor && l.within_cap)?.pct ?? null;
		const expected=first===r.prior_pct?'meets_floor':first==='100'?'normal_only':first?'higher_trial'
			:levels.some(l=>l.meets_floor)?'cap_exceeded':'below_floor';
		return x.first_pct===first && x.status===expected;
	});
}

// A malformed migration receipt cannot erase a valid exchange observation.
// A readback is never used to enable a trading control.
export function verifiedUpgrade(r: AccountRead | null) {
	const u = r?.upgrade;
	const count = (n:number) => Number.isSafeInteger(n) && n >= 0;
	if (!u || !r || u.version !== 1 || u.activation_allowed !== false || u.preview !== false
		|| !['standard','unified','portfolio_margin','dex_abstraction','unknown'].includes(r.account_mode ?? '')
		|| ![u.strategy_count,u.market_count,u.matched,u.closed,u.wallet_result_closes].every(count)
		|| ![u.market_limit,u.minimum_days,u.minimum_signals].every(timestamp)
		|| u.matched > u.strategy_count || u.wallet_result_closes > u.closed
		|| (u.matched > 0 && (u.reason !== 'observed' || !u.prior_ms || !timestamp(u.prior_ms) || u.prior_ms > r.observed_ms))
		|| !u.tier_counts || typeof u.tier_counts !== 'object' || Array.isArray(u.tier_counts)
		|| !Object.entries(u.tier_counts).every(([tier,n]) => ['25','50','75','100'].includes(tier) && count(n))
		|| Object.values(u.tier_counts).reduce((total,n)=>total+n,0) !== u.matched
		|| (u.basis_usd !== null && (!positive(u.basis_usd) || r.orders?.length !== 0 || r.positions?.length !== 0 || r.margin !== '0'))
		|| !Array.isArray(u.blockers) || !u.blockers.includes('signed_handoff_required')
		|| !count(u.research_matched) || !Array.isArray(u.research_reviews)
		|| u.research_reviews.length + u.research_matched !== u.matched
		|| !u.research_reviews.every(x=>x && text(x.strategy) && text(x.reason))
		|| !Array.isArray(u.exit_reviews) || !u.exit_reviews.every(text)
		|| !Array.isArray(u.reviews) || !u.reviews.every(x=>x && text(x.strategy) && text(x.reason))
		|| !Array.isArray(u.minimums) || u.minimums.length > u.matched
		|| !u.minimums.every(x=>x && text(x.strategy) && text(x.asset) && timestamp(x.at_ms) && x.at_ms <= (u.prior_ms || 0)
			&& (x.status==='unknown' || (u.basis_usd !== null && ['normal_only','below_floor','meets_floor','higher_trial','cap_exceeded'].includes(x.status)
				&& amount(x.entry_usd ?? '') && amount(x.units ?? '') && positive(x.reference ?? '') && positive(x.old_basis_usd ?? '')))) || !validTrialReport(u)) return null;
	return u;
}
