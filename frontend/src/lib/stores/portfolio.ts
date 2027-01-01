import { readable } from 'svelte/store';
import { ApiError } from '$lib/api/core';
import { getPortfolio, portfolioError, type PortfolioSnapshot } from '$lib/api/portfolio';
import { createRealtimeRefresh } from '$lib/utils/realtime';

const MAX_AGE_MS = 45_000;

export interface PortfolioState {
	value: PortfolioSnapshot | null;
	error: string;
	stale: boolean;
	loading: boolean;
}

export function createPortfolioStore() {
	let trigger = () => {};
	const initial: PortfolioState = { value: null, error: '', loading: true, stale: true };
	const { subscribe } = readable(initial, (set) => {
		if (typeof window === 'undefined') return;
		let disposed = false;
		let last: PortfolioSnapshot | null = null;
		let expiry: ReturnType<typeof setTimeout> | undefined;
		set(initial);
		const poller = createRealtimeRefresh(async () => {
			try {
				const next = await getPortfolio();
				if (disposed) return;
				if (next?.schema_version !== 1 || next.mode !== 'observe' || !next.budget || !next.scope_id
					|| !['mainnet', 'testnet', 'unknown'].includes(next.scope?.network)
					|| typeof next.scope.wallet !== 'string' || !next.scope.wallet.trim()
					|| !Number.isSafeInteger(next.as_of_ms) || !next.floors || !Array.isArray(next.reasons)
					|| ![next.groups, next.assets, next.legs].every(Array.isArray)
					|| (last?.scope_id === next.scope_id && next.as_of_ms < last.as_of_ms)) {
					throw new Error('Unsupported portfolio response');
				}
				// A cached or slow response does not renew the observation's lifetime.
				const age = Date.now() - next.as_of_ms;
				if (age < -5_000) throw new Error('Invalid portfolio timestamp');
				last = next;
				clearTimeout(expiry);
				if (age >= MAX_AGE_MS) {
					set({ value: last, error: 'Refresh overdue.', stale: true, loading: false });
					return;
				}
				set({ value: next, error: '', stale: false, loading: false });
				expiry = setTimeout(() => {
					if (!disposed) set({ value: last, error: 'Refresh overdue.', stale: true, loading: false });
				}, MAX_AGE_MS - Math.max(0, age));
			} catch (error) {
				if (disposed) return;
				clearTimeout(expiry);
				if (error instanceof ApiError && [401, 403].includes(error.status)) last = null;
				set({ value: last, error: portfolioError(error), stale: true, loading: false });
			}
		}, { fallbackMs: 20_000, wsDebounceMs: 800, pollWhenWsOfflineOnly: false });
		trigger = poller.trigger;
		poller.start();
		return () => {
			disposed = true;
			clearTimeout(expiry);
			poller.stop();
			trigger = () => {};
		};
	});
	return { subscribe, refresh: () => trigger() };
}

export const portfolio = createPortfolioStore();
