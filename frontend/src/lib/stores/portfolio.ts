import { readable } from 'svelte/store';
import { ApiError } from '$lib/api/core';
import { getPortfolio, portfolioError, type PortfolioSnapshot } from '$lib/api/portfolio';
import { createRealtimeRefresh } from '$lib/utils/realtime';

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
					|| !Number.isSafeInteger(next.as_of_ms) || !next.floors || !Array.isArray(next.reasons)
					|| ![next.groups, next.assets, next.legs].every(Array.isArray)
					|| (last?.scope_id === next.scope_id && next.as_of_ms < last.as_of_ms)) {
					throw new Error('Unsupported portfolio response');
				}
				last = next;
				clearTimeout(expiry);
				set({ value: next, error: '', stale: false, loading: false });
				expiry = setTimeout(() => {
					if (!disposed) set({ value: last, error: 'Refresh overdue.', stale: true, loading: false });
				}, 45_000);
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
