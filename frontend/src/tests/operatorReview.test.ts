import { afterEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { rebaselineEquityAnchors, resetTradingHalt, setLiveNotionalCeiling, triggerForvenEmergencyHalt } from '$lib/api/forven';
import { describeHalt, haltIdentity, operatorReview, readPositionCap, reviewHalt, reviewMode } from '$lib/stores/operatorReview';

afterEach(() => {
	vi.unstubAllGlobals();
	operatorReview.set(null);
});

describe('operator action reviews', () => {
	it('binds risk actions to the reviewed account and uses the canonical halt route', async () => {
		const request = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ ok: true })));
		vi.stubGlobal('fetch', request);
		await resetTradingHalt('account');
		await rebaselineEquityAnchors('account');
		await setLiveNotionalCeiling('S1', 100, 'account');
		await setLiveNotionalCeiling('S1', null, 'account');
		for (const [, options] of request.mock.calls) {
			expect(new Headers(options.headers).get('x-forven-account-scope')).toBe('account');
		}
		expect(JSON.parse(request.mock.calls[3][1].body)).toEqual({ ceiling_usd: null });
		await triggerForvenEmergencyHalt();
		expect(request.mock.calls[4][0]).toMatch(/\/api\/emergency-halt$/);
		expect(JSON.parse(request.mock.calls[4][1].body)).toEqual({ confirm: true });
	});

	it.each([Infinity, -Infinity, NaN, 0, -1, 0.001, 10.021])('never serializes %s to an instruction to clear a cap', async value => {
		const request = vi.fn();
		vi.stubGlobal('fetch', request);
		await expect(setLiveNotionalCeiling('S1', value)).rejects.toThrow(/positive/);
		expect(request).not.toHaveBeenCalled();
	});

	it('requires an explicit decimal amount in the cap editor', () => {
		for (const bad of ['', '  ', '.', '0xFF', '1e9', 'abc', '-1', 'Infinity', '0.001', '1.009', '0', '0.00']) {
			expect(readPositionCap(bad)).toBeUndefined();
		}
		expect(readPositionCap(' 45.25 ')).toBe(45.25);
		expect(readPositionCap('.01')).toBe(.01);
		expect(readPositionCap('0.29')).toBe(.29);
	});

	it('ignores duplicate requests and never invents a mode when status is missing', () => {
		reviewMode(null, 'auto');
		expect(get(operatorReview)).toBeNull();
		reviewHalt(null);
		reviewMode({ system_mode: 'manual' }, 'auto');
		expect(get(operatorReview)).toMatchObject({ kind: 'halt', network: null });
	});

	it('invalidates reviews after even a same-network account or halt change', () => {
		const dashboard = { account: { network: 'testnet', account_scope: 'alpha' }, paused: true };
		const before = haltIdentity(dashboard, {});
		expect(haltIdentity({ ...dashboard, account: { ...dashboard.account, account_scope: 'beta' } }, {})).not.toBe(before);
		expect(haltIdentity(dashboard, { daily_loss_halt: true })).not.toBe(before);
	});

	it('never treats a partial, stale or missing receipt as an emergency success', () => {
		const success = { ok: true, system_paused: true, closed: [], requires_reconciliation: false,
			unconfirmed_count: 0, open_live_rows: 0 };
		expect(describeHalt(success).ok).toBe(true);
		const confirmed = { coin: 'BTC', size: 0.04, side: 'sell' as const };
		expect(describeHalt({ ...success, closed: [confirmed] }).message).toContain('1 confirmed close.');
		for (const malformed of [{ ...confirmed, size: 0 }, { ...confirmed, coin: '' }, { ...confirmed, size: NaN }]) {
			const result = describeHalt({ ...success, closed: [malformed] });
			expect(result.ok).toBe(false);
			expect(result.message).not.toContain('1 confirmed close.');
		}
		for (const pending of [
			{ system_paused: false }, { open_live_rows: 1 }, { unconfirmed_count: 1 }, { requires_reconciliation: true },
			{ ok: false }, { closed: undefined },
		]) {
			expect(describeHalt({ ...success, ...pending }).ok).toBe(false);
		}
		expect(describeHalt({ ok: true, closed: [] }).message).toContain('unavailable');
	});
});
