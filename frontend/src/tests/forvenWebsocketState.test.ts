import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const { protocols } = vi.hoisted(() => ({ protocols: vi.fn(() => ['forven.v1', 'forven.auth.test']) }));
vi.mock('$lib/api/browserAccess', () => ({ liveProtocols: protocols }));
vi.mock('$lib/api', () => ({
	getForvenLiveWebSocketUrl: () => 'ws://127.0.0.1:8017/api/ws/live',
	getForvenLiveWebSocketUrls: () => ['ws://127.0.0.1:8017/api/ws/live'],
}));

import {
	connectForvenWs, disconnectForvenWs, forvenDaemonState, forvenLivePrices, forvenPositionPnl,
	forvenLastTrade, forvenRealtimeEvents, forvenRealtimeLogs, forvenWsConnected,
} from '$lib/stores/forvenWebSocket';

const clients: Channel[] = [];
class Channel extends EventTarget {
	static CONNECTING = 0;
	static OPEN = 1;
	static CLOSED = 3;
	readyState = 0;
	sent: string[] = [];
	constructor(readonly url: string, readonly protocols: string[]) {
		super();
		clients.push(this);
	}
	open() {
		this.readyState = Channel.OPEN;
		this.dispatchEvent(new Event('open'));
	}
	message(data: unknown) {
		this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(data) }));
	}
	send(body: string) { this.sent.push(body); }
	close() {
		this.readyState = Channel.CLOSED;
		this.dispatchEvent(new CloseEvent('close', { code: 1006 }));
	}
}

function connected(): Channel {
	connectForvenWs();
	const channel = clients.at(-1)!;
	channel.open();
	channel.message({ type: 'init', data: { last_prices: { BTC: 101 } }, positions: [{ id: 'T1' }] });
	return channel;
}

beforeEach(() => {
	vi.useFakeTimers();
	vi.spyOn(Math, 'random').mockReturnValue(0);
	vi.stubGlobal('WebSocket', Channel);
	clients.length = 0;
	protocols.mockClear();
});

afterEach(() => {
	disconnectForvenWs();
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
	vi.useRealTimers();
});

describe('live snapshot lifecycle', () => {
	it('waits for a snapshot and publishes the current marks before signalling connection', () => {
		const seen: number[] = [];
		const observe = () => seen.push(get(forvenLivePrices).BTC);
		window.addEventListener('forven:connected', observe);
		try {
			connectForvenWs();
			connectForvenWs();
			expect(clients).toHaveLength(1);
			const channel = clients[0];
			expect(channel.protocols).toEqual(['forven.v1', 'forven.auth.test']);
			expect(channel.url).toBe('ws://127.0.0.1:8017/api/ws/live');
			channel.open();
			expect(get(forvenWsConnected)).toBe(false);
			channel.message({ type: 'init', data: { last_prices: { BTC: 101, ETH: -1, ADA: 'text' } }, positions: [{ id: 'T1' }] });
			expect(get(forvenWsConnected)).toBe(true);
			expect(get(forvenLivePrices)).toEqual({ BTC: 101 });
			expect(get(forvenPositionPnl)).toEqual([{ id: 'T1' }]);
			expect(seen).toEqual([101]);
			channel.message({ type: 'ping', ts: 12 });
			expect(channel.sent.map(body => JSON.parse(body))).toEqual([{ type: 'pong', ts: 12 }]);
		} finally {
			window.removeEventListener('forven:connected', observe);
		}
	});

	it('coalesces 1000 price and PnL snapshots without dropping a trade or a risk event', () => {
		const channel = connected();
		const prices = vi.fn();
		const positions = vi.fn();
		const events: string[] = [];
		const record = (event: Event) => { events.push((event as CustomEvent).detail.type); };
		const offPrices = forvenLivePrices.subscribe(prices);
		const offPnl = forvenPositionPnl.subscribe(positions);
		prices.mockClear();
		positions.mockClear();
		window.addEventListener('forven:event', record);
		try {
			for (let n = 1; n <= 1000; n++) {
				channel.message({ type: 'batch', messages: [
					{ type: 'prices', prices: { BTC: n } },
					{ type: 'position_pnl', positions: [{ id: 'T1', current_price: n }] },
				] });
				if (n === 500) channel.message({ type: 'kill_switch_activated', data: {} });
				if (n === 700) channel.message({ type: 'trade', data: { id: 'T2' } });
			}
			expect(events).toEqual(['kill_switch_activated', 'trade']);
			expect(get(forvenLastTrade)?.data).toEqual({ id: 'T2' });
			vi.advanceTimersByTime(20);
			expect(prices).toHaveBeenCalledTimes(1);
			expect(positions).toHaveBeenCalledTimes(1);
			expect(get(forvenLivePrices)).toEqual({ BTC: 1000 });
			expect(get(forvenPositionPnl)).toEqual([{ id: 'T1', current_price: 1000 }]);
		} finally {
			offPrices();
			offPnl();
			window.removeEventListener('forven:event', record);
		}
	});

	it('clears stale marks, discards pending ticks and synchronizes exactly once on reconnect', () => {
		const reconnected = vi.fn();
		window.addEventListener('forven:reconnected', reconnected);
		try {
			const channel = connected();
			channel.message({ type: 'prices', prices: { BTC: 999 } });
			channel.close();
			expect(get(forvenWsConnected)).toBe(false);
			expect(get(forvenDaemonState)).toBeNull();
			expect(get(forvenLivePrices)).toEqual({});
			expect(get(forvenPositionPnl)).toEqual([]);
			vi.advanceTimersByTime(500);
			expect(clients.length).toBe(2);
			expect(protocols).toHaveBeenCalledTimes(2);
			clients[1].open();
			expect(reconnected).not.toHaveBeenCalled();
			clients[1].message({ type: 'init', data: { last_prices: { ETH: 2 } } });
			channel.message({ type: 'init', data: { last_prices: { BTC: 404 } } });
			expect(reconnected).toHaveBeenCalledTimes(1);
			vi.advanceTimersByTime(20);
			expect(get(forvenLivePrices)).toEqual({ ETH: 2 });
		} finally {
			window.removeEventListener('forven:reconnected', reconnected);
		}
	});

	it('backs off repeated short-lived connections and resets only after a stable stream', () => {
		connected().close();
		vi.advanceTimersByTime(500);
		expect(clients).toHaveLength(2);
		connected().close();
		vi.advanceTimersByTime(999);
		expect(clients).toHaveLength(2);
		vi.advanceTimersByTime(1);
		expect(clients).toHaveLength(3);
		const healthy = connected();
		vi.advanceTimersByTime(16_000);
		healthy.close();
		vi.advanceTimersByTime(500);
		expect(clients).toHaveLength(4);
	});

	it.each(['handshake', 'init', 'heartbeat'])('abandons a hung %s even without a close event', (phase) => {
		connectForvenWs();
		const channel = clients[0];
		if (phase !== 'handshake') channel.open();
		if (phase === 'heartbeat') channel.message({ type: 'init', data: {} });
		channel.close = vi.fn();
		vi.advanceTimersByTime(phase === 'heartbeat' ? 60_500 : 15_500);
		expect(channel.close).toHaveBeenCalledOnce();
		expect(get(forvenWsConnected)).toBe(false);
		expect(clients).toHaveLength(2);
		disconnectForvenWs();
		expect(vi.getTimerCount()).toBe(0);
	});

	it('bounds history, ignores malformed frames and clears private data when leaving', () => {
		const channel = connected();
		channel.message({ type: 'batch', messages: [
			null, 2, { type: 'logs', entries: {} }, { type: 'position_pnl', positions: 'bad' },
			{ type: 'prices', prices: { BTC: 22, invalid: 'x' } },
			{ type: 'logs', entries: Array.from({ length: 220 }, (_, i) => ({ id: i })) },
			...Array.from({ length: 240 }, (_, i) => ({ type: 'risk_alert', data: { id: i } })),
		] });
		channel.message(null);
		vi.advanceTimersByTime(20);
		expect(get(forvenRealtimeEvents)).toHaveLength(200);
		expect(get(forvenRealtimeLogs)).toHaveLength(200);
		expect(get(forvenRealtimeLogs)[0].id).toBe(219);
		expect(get(forvenPositionPnl)).toEqual([{ id: 'T1' }]);
		expect(get(forvenLivePrices)).toEqual({ BTC: 22 });
		disconnectForvenWs();
		expect(get(forvenRealtimeEvents)).toEqual([]);
		expect(get(forvenRealtimeLogs)).toEqual([]);
		expect(get(forvenLastTrade)).toBeNull();
		expect(vi.getTimerCount()).toBe(0);
	});
});
