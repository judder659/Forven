import { readable } from 'svelte/store';
import { getPilotStatus, type PilotStatus, type PilotView } from '$lib/api/pool';

type Mode = PilotStatus['allocation'] | 'checking';
export interface PilotState {
	localNetwork?: 'mainnet' | 'testnet';
	mode: Mode;
	reason: string | null;
	view: PilotView | null;
}

const timestamp = (x: unknown): x is number => Number.isSafeInteger(x) && Number(x)>0;
const amount = (x: unknown) => typeof x==='string' && /^-?\d+(\.\d+)?$/.test(x) && Number.isFinite(Number(x));
const optional = (x: unknown) => x===null || amount(x);
const strings = (x: unknown) => Array.isArray(x) && x.every(s=>typeof s==='string');
const id = (x: unknown) => typeof x==='string' && /^[a-f0-9]{12}$/.test(x);
const states=['running','paused','reduce_only','flatten','halted'];
const empty = (mode: Mode, reason: string): PilotState => ({ mode, reason, view:null });

export function validPilot(r: PilotStatus): boolean {
	if (!r || r.version!==1 || r.activation_allowed!==false || !timestamp(r.as_of_ms)
		|| !['pool','slots','compare','unknown'].includes(r.allocation)) return false;
	if (r.verified===false) return r.current===null && !!r.reason && r.valid_ms===0;
	const v=r.current;
	return r.verified===true && r.allocation==='pool' && !r.reason && !!v && timestamp(r.valid_ms)
		&& r.valid_ms<=5000 && id(v.account_tag) && id(v.release_tag)
		&& timestamp(v.at_ms) && v.at_ms<=r.as_of_ms && v.at_ms+5000>=r.as_of_ms+r.valid_ms
		&& ['mainnet','testnet'].includes(v.network) && states.includes(v.state)
		&& [v.active,v.connected,v.pending].every(b=>typeof b==='boolean')
		&& [v.days,v.eligible_signals,v.gaps,v.request_room,v.due_count,v.outstanding_funding].every(n=>Number.isSafeInteger(n) && n>=0)
		&& v.days>=7 && v.eligible_signals>=25
		&& [v.effective_ms,v.expires_ms,v.protect_until_ms].every(timestamp)
		&& v.effective_ms<v.expires_ms && v.expires_ms<v.protect_until_ms
		&& strings(v.blockers)
		&& [v.controls_ms,v.observation_ms,v.watch_ms,v.watch_until_ms,v.lease_until_ms,v.feed_ms].every(x=>x===null||timestamp(x))
		&& (v.blockers.includes('watchdog_required') || (v.watch_ms!==null && v.watch_until_ms!==null
			&& v.watch_ms<=v.at_ms && v.watch_until_ms<=v.watch_ms+3000 && v.watch_until_ms>=r.as_of_ms+r.valid_ms))
		&& (!v.outstanding_funding || v.blockers.includes('funding_pending'))
		&& optional(v.equity) && optional(v.available)
		&& amount(v.max_loss) && amount(v.max_stress)
		&& Array.isArray(v.markets) && !!v.markets.length && v.markets.every(c=>
			!!c?.asset && typeof c.covered==='boolean' && [c.long,c.short,c.after_long_exit,c.after_short_exit].every(amount)
			&& [c.venue,c.mark,c.stop,c.margin,c.leverage,c.stress].every(optional))
		&& Array.isArray(v.legs) && v.legs.every(l=>l?.strategy && ['long','short'].includes(l.side)
			&& [l.units,l.stop,l.entry,l.fees,l.funding].every(amount) && [l.leverage,l.net,l.target].every(optional))
		&& Array.isArray(v.roster) && v.roster.length>0 && v.roster.every(s=>s?.strategy && typeof s.stage==='string' && strings(s.holds) && optional(s.tier))
		&& Array.isArray(v.choices) && v.choices.every(c=>c?.strategy && strings(c.reasons) && timestamp(c.at_ms)
			&& [c.tier,c.normal,c.minimum,c.exit_value,c.loss,c.forward,c.costs,c.initial,c.units,c.min_exit,c.stop,c.requested].every(optional))
		&& Array.isArray(v.activity) && v.activity.every(item=>item?.asset && timestamp(item.at_ms)
			&& strings(item.strategies) && Array.isArray(item.allocations) && item.allocations.length===item.strategies.length
			&& item.allocations.every((a,i)=>a?.strategy===item.strategies[i] && [a.units,a.charges,a.funding].every(amount))
			&& optional(item.price) && [item.units,item.charges,item.funding].every(amount))
		&& Array.isArray(v.checks) && v.checks.every(c=>c?.name && amount(c.used) && amount(c.limit));
}

export function watchPilot(fetchView=getPilotStatus) {
	const initial=empty('checking','connecting');
	let refresh=()=>{};
	const {subscribe}=readable<PilotState>(initial,(set)=>{
		set(initial);
		if (typeof window==='undefined') return;
		let stopped=false;
		let timer:ReturnType<typeof setTimeout>,expiry:ReturnType<typeof setTimeout>;
		let controller: AbortController | null=null;
		let validUntil=0;
		let mode:Mode='checking', watermark=0, selected='';
		const unavailable=(why:string)=>set(empty(mode==='checking'?'unknown':mode,why));
		const read=async()=>{
			if (stopped || controller) return;
			clearTimeout(timer);
			const start=performance.now();
			controller=new AbortController();
			let interval=1600;
			try {
				const response=await fetchView(controller.signal);
				if (stopped) return;
				if (!validPilot(response)) throw Error('Invalid status');
				mode=response.allocation;
				clearTimeout(expiry);
				const v=response.current;
				if (!v) {
					if (mode==='slots'||mode==='compare') interval=20000;
					if (!selected && mode==='pool' && response.reason==='signed_status_required'
						&& (response.read_only_network==='mainnet' || response.read_only_network==='testnet')) {
						set({ ...empty(mode,response.reason), localNetwork:response.read_only_network });
						interval=5000;
					} else {
						unavailable(response.reason||'status_unverified');
					}
					return;
				}
				const now=performance.now();
				const deadline=start+response.valid_ms;
				const lifetime=Math.floor((v.at_ms===watermark ? Math.min(deadline,validUntil) : deadline)-now);
				const key=[v.network,v.account_tag,v.release_tag].join('/');
				if (selected && key!==selected) { unavailable('display_scope_mismatch'); return; }
				if (lifetime<=0 || v.at_ms<watermark) { unavailable('display_expired'); return; }
				selected=key;
				validUntil=lifetime+now;
				watermark=v.at_ms;
				interval=Math.max(150, Math.min(1000,Math.floor(lifetime*.55)));
				set({mode,reason:null,view:v});
				expiry=setTimeout(()=>unavailable('display_expired'),lifetime);
			} catch {
				if (!stopped) unavailable('status_unverified');
			} finally {
				controller=null;
				if (!stopped) timer=setTimeout(read,interval);
			}
		};
		refresh=()=>{void read();};
		function visible() {
			if (document.visibilityState==='visible') {
				// Drop signed claims immediately on resume. The local desk has no
				// signed claims, and its own observer expires and rechecks the wallet.
				// Keep the selected chart and tabs mounted while it does so.
				if (mode==='pool' && selected) unavailable('connecting');
				refresh();
			}
		}
		document.addEventListener('visibilitychange',visible);
		refresh();
		return ()=>{
			stopped=true;
			controller?.abort();
			clearTimeout(timer);
			clearTimeout(expiry);
			document.removeEventListener('visibilitychange',visible);
			refresh=()=>{};
		};
	});
	return {subscribe,refresh:()=>refresh()};
}
export const pilot=watchPilot();
