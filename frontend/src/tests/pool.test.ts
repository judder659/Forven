import { describe, expect, it } from 'vitest';
import type { Draft, PoolSnapshot, Preview } from '$lib/api/pool';
import { eligibleRule, matches, pct, validSnapshot } from '$lib/components/portfolio/poolDisplay';

const account = {
	version:1, scope_id:'wallet1', scope:{wallet:'one'}, as_of_ms:250,
	revision:4, activation_allowed:false, reasons:[], budget:{}, limits:{},
	presets:{}, policy:{}, coins:[], evidence:{rows:[]}, week:{groups:{}}, comparison:{gaps:{}}
} as unknown as PoolSnapshot;
const draft: Draft = {scope_id:'wallet1',scenario:{equity:'20',fraction:'0.20000000',side:'short'}};
const receipt = {
	version:1, scope_id:'wallet1', revision:4, activation_allowed:false, network:'simulation',
	scenario:{...draft.scenario,fraction:'0.2'}, digest:'confirmed', effective_ms:300,
	expires_ms:120300, after:{decision:{}}
} as unknown as Preview;

describe('Shared capital',()=>{
	it('accepts a current complete view only for the selected account',()=>{
		expect(validSnapshot(account, 'wallet1', null,200)).toBe(true);
		expect(validSnapshot(account, 'wallet1', null,251)).toBe(false);
		expect(validSnapshot(account, 'wallet2', null)).toBe(false);
		expect(validSnapshot(account, 'wallet1', {...account,revision:5})).toBe(false);
		expect(validSnapshot(account, 'wallet1', {...account,as_of_ms:251})).toBe(false);
		expect(validSnapshot({...account,week:undefined as never}, 'wallet1',null)).toBe(false);
		expect(validSnapshot({...account,activation_allowed:true as never}, 'wallet1',null)).toBe(false);
	});
	it('discards early, stale, late, changed or mismatched proposals',()=>{
		expect(matches(receipt,draft,account,300)).toBe(true);
		expect(matches(receipt,draft,account,120299)).toBe(true);
		expect(matches(receipt,draft,account,120300)).toBe(false);
		expect(matches(receipt,draft,account,299)).toBe(false);
		expect(matches(receipt,draft,{...account,revision:5},300)).toBe(false);
		expect(matches(receipt,{...draft,scope_id:'wallet2'},account,300)).toBe(false);
		for (const change of [{side:'long' as const},{equity:'200'},{fraction:'0.21'}]) {
			expect(matches(receipt,{...draft,scenario:{...draft.scenario,...change}},account,300)).toBe(false);
		}
	});
	it('uses unrounded pace at the band boundaries and preserves unknowns',()=>{
		expect(['12','11.9999','3','2.999999999','0',null].map(pace=>eligibleRule({pace})))
			.toEqual(['fast','regular','regular','slow',null,null]);
		expect(pct('')).toBe('Unknown');
		expect(pct('0.50')).toBe('50%');
	});
});
