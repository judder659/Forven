import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { cleanup, render, screen, within } from '@testing-library/svelte';
import GlobalControlStrip from '$lib/components/forven/GlobalControlStrip.svelte';
import { startHeartbeat, stopHeartbeat, triggerHeartbeat } from '$lib/stores/heartbeat';
import { forvenDashboard, forvenOpenTrades, forvenRisk, shellHealth } from '$lib/stores/forven';
import { navIndicators } from '$lib/stores/navMetrics';
import { createRealtimeRefresh } from '$lib/utils/realtime';

const api = vi.hoisted(() => ({ fleet: vi.fn(), heartbeat: vi.fn(), census: vi.fn(), risk: vi.fn() }));
vi.mock('$lib/api/dashboard', () => ({ getLiveFleet: api.fleet }));
vi.mock('$lib/stores/pilot', async () => ({
	pilot: (await import('svelte/store')).readable({ mode: 'slots', view: null }),
}));
vi.mock('$lib/api', () => ({
	getSystemHeartbeat: api.heartbeat, getShellHeartbeat: api.heartbeat, getForvenRisk: api.risk,
}));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/stores/dataManager', () => ({ loadSlaCensus: api.census }));
vi.mock('$lib/components/data-manager/health', () => ({ buildDataNavIndicator: (value: unknown) => value }));

let hidden = false;
const indicator = { count: 2, item_ids: ['1', '2'] };
const snapshot = {
	dashboard: { live_bot_count: 2 }, risk: { kill_switch_active: true },
	open_trades: [{ id: 'T1', execution_type: 'live' }],
	nav_indicators: { '/live-trades': indicator }, unavailable: [],
};

function pending<T>() {
	let resolve!: (value: T) => void;
	const promise = new Promise<T>(r => resolve = r);
	return { promise, resolve };
}

beforeEach(() => {
	vi.useFakeTimers();
	hidden = false;
	vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
	api.heartbeat.mockReset().mockResolvedValue(snapshot);
	api.fleet.mockReset().mockResolvedValue({ strategies: [], live_bots_armed: 0, generated_at: new Date().toISOString() });
	api.census.mockReset().mockResolvedValue(null);
	api.risk.mockReset();
	forvenDashboard.set(null);
	forvenRisk.set(null);
	forvenOpenTrades.set([]);
	navIndicators.set({});
});

afterEach(() => {
	cleanup();
	stopHeartbeat();
	vi.restoreAllMocks();
	vi.useRealTimers();
});

describe('shell refresh', () => {
	it('never treats stale or conflicting fleet counts as proof of a paper-only account', async () => {
		const dashboard = { execution_mode: 'paper', account: { network: 'testnet' }, live_strategy_count: 0, live_bot_count: 0 };
		api.heartbeat.mockResolvedValue({ ...snapshot, dashboard, open_trades: [], risk: { open_positions: 0 } });
		const initial = pending<unknown>();
		api.fleet.mockReturnValueOnce(initial.promise);
		render(GlobalControlStrip);
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(1);
		const strip = screen.getByTestId('global-control-strip');
		expect(strip.textContent).toContain('Checking exposure');
		initial.resolve({ strategies: [], live_bots_armed: 1, generated_at: new Date().toISOString() });
		await vi.advanceTimersByTimeAsync(1);
		expect(strip.textContent).toContain('testnet · 1 bot');
		expect(strip.textContent).toContain('Counts disagree · Review exposure');
		expect(strip.textContent).not.toContain('Paper ·');
		api.fleet.mockRejectedValueOnce(new Error('offline'));
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(strip.textContent).toContain('last known');
		expect(strip.textContent).toContain('1 bot');
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(strip.textContent).toContain('Paper · testnet configured');
		expect(strip.textContent).not.toContain('Counts disagree');
		api.fleet.mockResolvedValueOnce({ strategies: [], live_bots_armed: 0, generated_at: new Date(Date.now() - 180_000).toISOString() });
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(strip.textContent).toContain('Exposure unknown');
	});

	it('renders the risk halt and exposures before a slow census and merges the badge later', async () => {
		const census = pending<unknown>();
		api.census.mockReturnValueOnce(census.promise);
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(0);
		expect(get(forvenRisk)).toEqual(snapshot.risk);
		expect(get(forvenOpenTrades)).toEqual(snapshot.open_trades);
		expect(get(shellHealth)).toBe('ready');
		expect(get(navIndicators)).toEqual(snapshot.nav_indicators);
		census.resolve(indicator);
		await vi.advanceTimersByTimeAsync(1);
		expect(get(navIndicators)).toEqual({ ...snapshot.nav_indicators, '/data': indicator });
	});

	it('refreshes sidebar badges without launching additional fleet reads', async () => {
		const initial = pending<unknown>();
		api.fleet.mockReturnValueOnce(initial.promise);
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(0);
		for (const type of ['task_status_changed', 'approval_resolved', 'notification']) {
			window.dispatchEvent(new CustomEvent('forven:event', {
				detail: { type, data: { actionable: true } },
			}));
			await vi.advanceTimersByTimeAsync(1500);
		}
		expect(api.heartbeat).toHaveBeenCalledTimes(4);
		expect(api.fleet).toHaveBeenCalledOnce();

		initial.resolve({ strategies: [], live_bots_armed: 0, generated_at: new Date().toISOString() });
		await vi.advanceTimersByTimeAsync(60_000);
		expect(api.fleet).toHaveBeenCalledTimes(2);
	});

	it('queues a fresh fleet read after exposure events while the prior read is pending', async () => {
		const initial = pending<unknown>();
		api.fleet.mockReturnValueOnce(initial.promise);
		startHeartbeat();
		for (const event of ['trade', 'strategy_transition', 'kill_switch_activated']) {
			window.dispatchEvent(new CustomEvent('forven:event', { detail: { event } }));
			await vi.advanceTimersByTimeAsync(1500);
		}
		expect(api.heartbeat).toHaveBeenCalledTimes(4);
		expect(api.fleet).toHaveBeenCalledOnce();

		initial.resolve({ strategies: [], live_bots_armed: 0, generated_at: new Date().toISOString() });
		await vi.advanceTimersByTimeAsync(1500);
		expect(api.fleet).toHaveBeenCalledTimes(2);
	});

	it('keeps known exposure when a section or the whole server fails, and recovers', async () => {
		const noise = vi.spyOn(console, 'error').mockImplementation(() => {});
		api.census.mockResolvedValueOnce(indicator);
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(1);
		api.heartbeat.mockResolvedValueOnce({
			...snapshot, risk: { kill_switch_active: false }, unavailable: ['open_trades'],
			open_trades: null, nav_indicators: {},
		});
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(get(shellHealth)).toBe('stale');
		expect(get(forvenOpenTrades)).toEqual(snapshot.open_trades);
		expect(get(forvenRisk)?.kill_switch_active).toBe(false);
		expect(get(navIndicators)).toEqual({ ...snapshot.nav_indicators, '/data': indicator });
		api.heartbeat.mockRejectedValueOnce(new Error('offline'));
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(get(shellHealth)).toBe('stale');
		expect(get(forvenOpenTrades)).toEqual(snapshot.open_trades);
		expect(noise).not.toHaveBeenCalled();
		triggerHeartbeat();
		await vi.advanceTimersByTimeAsync(1500);
		expect(get(shellHealth)).toBe('ready');
	});

	it('does not overwrite fresher reads while waiting for a response', async () => {
		const request = pending<unknown>();
		api.heartbeat.mockReturnValueOnce(request.promise);
		startHeartbeat();
		forvenDashboard.set({ live_strategy_count: 4 });
		forvenOpenTrades.set([{ id: 'T5', execution_type: 'live' }]);
		request.resolve(snapshot);
		await vi.advanceTimersByTimeAsync(1);
		expect(get(forvenDashboard)).toEqual({ live_strategy_count: 4 });
		expect(get(forvenOpenTrades)[0].id).toBe('T5');
		expect(get(forvenRisk)).toEqual(snapshot.risk);
	});

	it('discards old shell and census reads across stop and restart', async () => {
		const request = pending<unknown>();
		const census = pending<unknown>();
		api.heartbeat.mockReturnValueOnce(request.promise).mockResolvedValueOnce({ ...snapshot, open_trades: [] });
		api.census.mockReturnValueOnce(census.promise);
		startHeartbeat();
		stopHeartbeat();
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(1);
		request.resolve(snapshot);
		census.resolve(indicator);
		await vi.advanceTimersByTimeAsync(1);
		expect(get(navIndicators)['/data']).toBeUndefined();
		expect(get(forvenOpenTrades)).toEqual([]);
	});
});

describe('startup recovery in the global control strip', () => {
	const ready = {
		...snapshot,
		dashboard: {
			trading_allowed: true, paused: false,
			account: { network: 'testnet' },
			risk: { kill_switch_active: false, daily_loss_halt: false },
			recovery: { active: false, status: 'ok', requires_operator: false },
			circuit_breakers: { hl_price: 'closed', hl_trade: 'closed', hl_account: 'closed' },
		},
		risk: {
			system_paused: false, kill_switch_active: false, daily_loss_halt: false,
			recovery_active: false, recovery_status: 'ok', recovery_requires_operator: false,
		},
	};
	const checking = {
		...ready,
		dashboard: {
			...ready.dashboard, trading_allowed: false, trading_reason: 'Startup exchange recovery active',
			recovery: { active: true, status: 'checking', requires_operator: false },
		},
		risk: { ...ready.risk, recovery_active: true, recovery_status: 'checking' },
	};

	async function boot() {
		api.heartbeat.mockResolvedValueOnce(checking);
		render(GlobalControlStrip);
		startHeartbeat();
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.getByTestId('trading-halted-banner').textContent).toContain('Startup exchange recovery active');
		expect(within(screen.getByTestId('global-control-strip')).getByText('Halted')).toBeTruthy();
	}

	it('refreshes a quiet page before the minute poll and only clears both warnings on the shell response', async () => {
		const refresh = pending<unknown>();
		api.risk.mockResolvedValue(ready.risk);
		await boot();
		api.heartbeat.mockReturnValueOnce(refresh.promise);
		await vi.advanceTimersByTimeAsync(6500);
		expect(api.heartbeat).toHaveBeenCalledTimes(2);
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
		refresh.resolve(ready);
		await vi.advanceTimersByTimeAsync(1);
		expect(screen.queryByTestId('trading-halted-banner')).toBeNull();
		expect(within(screen.getByTestId('global-control-strip')).queryByText('Halted')).toBeNull();
		await vi.advanceTimersByTimeAsync(40_000);
		expect(api.risk).toHaveBeenCalledOnce();
		expect(api.heartbeat).toHaveBeenCalledTimes(2);
	});

	it('retains a new operator hold and does not keep checking the venue after a terminal response', async () => {
		const blocked = { ...ready.risk, recovery_status: 'blocked', recovery_active: true, recovery_requires_operator: true };
		api.risk.mockResolvedValue(blocked);
		await boot();
		api.heartbeat.mockResolvedValue({ ...ready, risk: blocked });
		await vi.advanceTimersByTimeAsync(40_000);
		expect(get(forvenRisk)).toEqual(blocked);
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
		expect(screen.queryByText('Reset Halt')).toBeNull();
		expect(api.risk).toHaveBeenCalledOnce();
		expect(api.heartbeat).toHaveBeenCalledTimes(2);
	});

	it('backs off while still checking, keeps the previous halt on errors, then retries without a reset', async () => {
		api.risk.mockResolvedValueOnce(checking.risk).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(ready.risk);
		await boot();
		api.heartbeat.mockResolvedValue(ready);
		await vi.advanceTimersByTimeAsync(13_000);
		expect(api.risk).toHaveBeenCalledTimes(2);
		expect(api.heartbeat).toHaveBeenCalledOnce();
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
		expect(screen.getByTestId('shell-stale')).toBeTruthy();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(api.heartbeat).toHaveBeenCalledTimes(2);
		expect(screen.queryByTestId('trading-halted-banner')).toBeNull();
		expect(screen.queryByTestId('shell-stale')).toBeNull();
	});

	it('preserves the hold across partial and failed shell reads and then shows a new kill switch', async () => {
		api.risk.mockResolvedValue(ready.risk);
		await boot();
		api.heartbeat
			.mockResolvedValueOnce({ ...ready, risk: null, unavailable: ['risk'] })
			.mockRejectedValueOnce(new Error('offline'))
			.mockResolvedValue({ ...ready, risk: { ...ready.risk, kill_switch_active: true } });
		await vi.advanceTimersByTimeAsync(11_000);
		expect(api.heartbeat).toHaveBeenCalledTimes(2);
		expect(get(forvenRisk)).toEqual(checking.risk);
		expect(screen.getByTestId('shell-stale')).toBeTruthy();
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
		await vi.advanceTimersByTimeAsync(3500);
		expect(api.heartbeat).toHaveBeenCalledTimes(3);
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(screen.queryByTestId('shell-stale')).toBeNull();
		expect(within(screen.getByTestId('global-control-strip')).getByText('Kill Switch')).toBeTruthy();
		expect(screen.getByTestId('trading-halted-banner')).toBeTruthy();
	});

	it('defers checks in the background and ignores an older probe after restart', async () => {
		const probe = pending<unknown>();
		api.risk.mockReturnValueOnce(probe.promise);
		await boot();
		hidden = true;
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(20_000);
		expect(api.risk).not.toHaveBeenCalled();
		hidden = false;
		api.heartbeat.mockResolvedValueOnce(checking);
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(5000);
		expect(api.risk).toHaveBeenCalledOnce();
		stopHeartbeat();
		api.heartbeat.mockResolvedValue(ready);
		startHeartbeat();
		probe.resolve(ready.risk);
		await vi.advanceTimersByTimeAsync(20_000);
		expect(api.heartbeat).toHaveBeenCalledTimes(3);
		expect(api.risk).toHaveBeenCalledOnce();
	});
});

describe('event refresh lifecycle', () => {
	it('reads only once on mount, initial handshake, foreground and reconnect respectively', async () => {
		const refresh = vi.fn();
		const c = createRealtimeRefresh(refresh, { fallbackMs: 30000, pollWhenWsOfflineOnly: false });
		try {
			c.start();
			c.start();
			window.dispatchEvent(new Event('forven:connected'));
			await vi.advanceTimersByTimeAsync(2500);
			expect(refresh).toHaveBeenCalledTimes(1);
			hidden = true;
			document.dispatchEvent(new Event('visibilitychange'));
			hidden = false;
			document.dispatchEvent(new Event('visibilitychange'));
			await vi.advanceTimersByTimeAsync(2500);
			expect(refresh).toHaveBeenCalledTimes(2);
			window.dispatchEvent(new Event('forven:connected'));
			window.dispatchEvent(new Event('forven:reconnected'));
			await vi.advanceTimersByTimeAsync(2500);
			expect(refresh).toHaveBeenCalledTimes(3);
		} finally {
			c.stop();
		}
	});

	it('cannot rearm a stopped refresh or unlock the next generation', async () => {
		const first = pending<void>();
		const second = pending<void>();
		const refresh = vi.fn().mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
		const c = createRealtimeRefresh(refresh, { fallbackMs: 30000 });
		c.start();
		c.stop();
		c.trigger();
		await vi.advanceTimersByTimeAsync(1500);
		expect(refresh).toHaveBeenCalledTimes(1);
		c.start();
		first.resolve();
		await vi.advanceTimersByTimeAsync(1);
		c.trigger();
		await vi.advanceTimersByTimeAsync(1500);
		expect(refresh).toHaveBeenCalledTimes(2);
		second.resolve();
		await vi.advanceTimersByTimeAsync(1500);
		expect(refresh).toHaveBeenCalledTimes(3);
		c.stop();
	});
});
