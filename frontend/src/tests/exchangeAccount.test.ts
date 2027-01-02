import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AccountRead } from '$lib/api/exchangeAccount';
import { observeAccount, validAccount } from '$lib/stores/exchangeAccount';
import { watchPilot, type PilotState } from '$lib/stores/pilot';
import { snapshot } from './pilotFixture';

const sample = (): AccountRead => ({
	source: 'hyperliquid', network: 'mainnet', account_tag: 'ab0123456789',
	observed_ms: Date.now() - 100, as_of_ms: Date.now(), valid_ms: 29900, activation_allowed: false,
	cash: { total: '123.4', hold: '0' }, margin: '0', positions: [], orders: [], fills: []
});

afterEach(() => vi.useRealTimers());

describe('Read-only account desk', () => {
	it('keeps incomplete observations distinct from zero balances or empty lists', () => {
		vi.useFakeTimers();
		const r = sample();
		expect(validAccount({ ...r, positions: null, orders: null, cash: null }, 'mainnet')).toBe(true);
		for (const change of [
			{ activation_allowed: true }, { network: 'testnet' }, { cash: {total:'-1',hold:'0'} },
			{ observed_ms: r.as_of_ms+10 }, { valid_ms: 30000 }, { margin: 'NaN' },
			{ positions: [{}] }, { orders: [{}] }, { fills: [{}] }, { account_tag: 'not-an-id' }
		]) expect(validAccount({ ...r, ...change } as AccountRead, 'mainnet')).toBe(false);
	});

	it('discards expired observations even if the next poll hangs', async () => {
		vi.useFakeTimers();
		let calls = 0;
		const observer = observeAccount('mainnet', async () => calls++ ? new Promise<never>(()=>{}) : sample());
		const states: (AccountRead | null)[] = [];
		const stop = observer.subscribe(s => states.push(s.view));
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)?.cash?.total).toBe('123.4');
		await vi.advanceTimersByTimeAsync(30000);
		expect(states.at(-1)).toBeNull();
		expect(calls).toBe(2);
		stop();
	});

	it('drops wallet changes and closes its poll on navigation', async () => {
		vi.useFakeTimers();
		let calls = 0;
		const observer = observeAccount('mainnet', async () => calls++ ? {...sample(), account_tag:'ff1234567890'} : sample());
		const states: (AccountRead | null)[] = [];
		const stop = observer.subscribe(s => states.push(s.view));
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)).not.toBeNull();
		observer.refresh();
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)).toBeNull();
		stop();
		await vi.advanceTimersByTimeAsync(60_000);
		expect(calls).toBe(2);
	});

	it('keeps the local chart mounted on focus while clearing any previous signed claims', async () => {
		vi.useFakeTimers();
		for (const signed of [false, true]) {
			let calls = 0;
			const pilot = watchPilot(async () => {
				if (calls++) return new Promise<never>(() => {});
				return signed ? snapshot(Date.now()) : {
					version:1, allocation:'pool', verified:false, current:null, reason:'signed_status_required',
					activation_allowed:false, as_of_ms:Date.now(), valid_ms:0, read_only_network:'mainnet'
				};
			});
			const states: PilotState[] = [];
			const stop = pilot.subscribe(v => states.push(v));
			try {
				await vi.advanceTimersByTimeAsync(10);
				expect(!!states.at(-1)?.view).toBe(signed);
				document.dispatchEvent(new Event('visibilitychange'));
				expect(calls).toBe(2);
				expect(states.at(-1)?.view).toBeNull();
				expect(states.at(-1)?.localNetwork).toBe(signed ? undefined : 'mainnet');
			} finally {
				stop();
			}
		}
	});

	it('never substitutes a local observation for a previously signed account', async () => {
		vi.useFakeTimers();
		let signed = true;
		const store = watchPilot(async () => signed ? snapshot(Date.now()) : {
			version:1, allocation:'pool', verified:false, current:null, reason:'signed_status_required',
			activation_allowed:false, as_of_ms:Date.now(), valid_ms:0, read_only_network:'mainnet'
		});
		const states:PilotState[]=[];
		const stop=store.subscribe(v=>states.push(v));
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)?.view).toBeTruthy();
		signed = false;
		store.refresh();
		await vi.advanceTimersByTimeAsync(10);
		expect(states.at(-1)?.view).toBeNull();
		expect(states.at(-1)?.localNetwork).toBeUndefined();
		stop();
	});
});
