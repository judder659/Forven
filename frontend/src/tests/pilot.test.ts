import { describe, expect, it, vi, afterEach } from 'vitest';
import { snapshot } from './pilotFixture';
import { validPilot, watchPilot, type PilotState } from '$lib/stores/pilot';
import { explain, nextAction, position, protection } from '$lib/components/portfolio/pilotDisplay';

afterEach(()=>vi.useRealTimers());

describe('Authenticated portfolio status',()=>{
	it('explains why the signed report is unavailable on an unsupported host',()=>{
		expect(explain('unsupported_service_host')).toContain('POSIX host');
	});

	it('exposes only verified balances within a bounded interval',()=>{
		const s=snapshot(Date.now());
		expect(validPilot(s)).toBe(true);
		for(const patch of [{activation_allowed:true},{valid_ms:5001},{verified:false},{as_of_ms:2},{allocation:'slots'}]) {
			expect(validPilot({...s,...patch} as typeof s)).toBe(false);
		}
		for(const patch of [{equity:'Infinity'},{legs:[{}]},{markets:[]},{watch_until_ms:null},{watch_until_ms:s.as_of_ms+100},{outstanding_funding:1},{account_tag:'wallet'},{choices:[{}]},{activity:[{}]}]){
			expect(validPilot({...s,current:{...s.current!,...patch}} as typeof s)).toBe(false);
		}
	});

	it('keeps a zero net transparent and never offers full size when normal fails',()=>{
		const v=snapshot(Date.now()).current!;
		expect(position(v.markets[0].after_long_exit)).toBe('Short 0.001');
		expect(protection(v.markets[0])).toMatch(/Virtual exits/);
		expect(protection({...v.markets[0],covered:false})).toContain('unconfirmed');
		expect(nextAction(v.choices[0],v.roster[2])).toMatch(/skip the reduced trial/);
		expect(nextAction(v.choices[0],v.roster[0])).not.toMatch(/skip/);
		expect(nextAction({...v.choices[0],fit:'neither'},v.roster[2])).toContain('No exception');
	});

	it('clears values on timeout even when a second request hangs',async()=>{
		vi.useFakeTimers();
		let calls=0;
		const first=snapshot(Date.now());
		const store=watchPilot(async()=>calls++ ? new Promise<never>(()=>{}) : first);
		const states:PilotState[]=[];
		const stop=store.subscribe(v=>states.push(v));
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)?.view?.equity).toBe('2000');
		await vi.advanceTimersByTimeAsync(2900);
		expect(states.at(-1)?.view).toBeNull();
		expect(states.at(-1)?.reason).toBe('display_expired');
		stop();
	});
	it('cannot extend a frozen receipt or silently switch identities',async()=>{
		vi.useFakeTimers();
		const first=snapshot(Date.now());
		let next=first;
		const store=watchPilot(async()=>next);
		const states:PilotState[]=[];
		const stop=store.subscribe(v=>states.push(v));
		await vi.advanceTimersByTimeAsync(2650);
		expect(states.at(-1)?.view).toBeNull();
		next=snapshot(Date.now());
		next.current!.account_tag='ff0102030405';
		store.refresh();
		await vi.advanceTimersByTimeAsync(40);
		expect(states.at(-1)?.reason).toBe('display_scope_mismatch');
		stop();
	});
});
