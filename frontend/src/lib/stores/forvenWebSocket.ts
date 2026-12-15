import { writable, readonly } from 'svelte/store';
import { getForvenLiveWebSocketUrl } from '$lib/api';
import { liveProtocols } from '$lib/api/browserAccess';

export const forvenDaemonState = writable<Record<string, unknown> | null>(null);
export const forvenLivePrices = writable<Record<string, number>>({});
export const forvenPositionPnl = writable<Array<Record<string, unknown>>>([]);
export const forvenRealtimeLogs = writable<Array<Record<string, unknown>>>([]);
export const forvenLastTrade = writable<Record<string, unknown> | null>(null);
export const forvenRealtimeEvents = writable<Array<Record<string, unknown>>>([]);

const _wsConnected = writable(false);
export const forvenWsConnected = readonly(_wsConnected);

const MAX_LOGS = 200;
const RECONNECT_BASE_MS = 1_000;
const RECONNECT_MAX_MS = 30_000;
const STABLE_CONNECTION_MS = 15_000;
const START_TIMEOUT_MS = 15_000;
const HEARTBEAT_TIMEOUT_MS = 60_000;
const FRAME_MS = 16;
type Packet = Record<string, unknown>;

let ws: WebSocket | null = null;
let detach: (() => void) | null = null;
let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let reconnectAttempts = 0;
let frameTimer: ReturnType<typeof setTimeout> | null = null;
let pendingPrices: Record<string, number> | null = null;
let pendingPnl: Packet[] | null = null;

function isPacket(value: unknown): value is Packet {
	return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function marks(prices: Packet): Record<string, number> {
	return Object.fromEntries(
		Object.entries(prices).filter((entry): entry is [string, number] =>
			typeof entry[1] === 'number' && Number.isFinite(entry[1]) && entry[1] > 0)
	);
}

function clearFrame(): void {
	if (frameTimer !== null) clearTimeout(frameTimer);
	frameTimer = null;
	pendingPrices = null;
	pendingPnl = null;
}

// Prices and position marks are complete snapshots. Only these two streams
// may supersede earlier values. Deliver orders, risk and approvals immediately.
function scheduleFrame(): void {
	if (frameTimer !== null) return;
	frameTimer = setTimeout(() => {
		frameTimer = null;
		const prices = pendingPrices;
		const positions = pendingPnl;
		pendingPrices = null;
		pendingPnl = null;
		if (prices) forvenLivePrices.set(prices);
		if (positions) forvenPositionPnl.set(positions);
	}, FRAME_MS);
}

function clearSnapshot(): void {
	clearFrame();
	_wsConnected.set(false);
	forvenLivePrices.set({});
	forvenPositionPnl.set([]);
	forvenDaemonState.set(null);
	forvenLastTrade.set(null);
}

function handleEvent(data: Packet): void {
	switch (data.type) {
		case 'prices':
			if (isPacket(data.prices)) {
				pendingPrices = marks(data.prices);
				scheduleFrame();
			}
			break;
		case 'position_pnl': {
			const rows = data.positions ?? data.data;
			if (Array.isArray(rows) && rows.every(isPacket)) {
				pendingPnl = rows;
				scheduleFrame();
			}
			break;
		}
		case 'logs': {
			const entries = data.entries ?? data.logs;
			if (!Array.isArray(entries)) return;
			// The wire sends oldest first. Keep the most recent lines on top.
			const newest = entries.slice(-MAX_LOGS).filter(isPacket).reverse();
			forvenRealtimeLogs.update(current => [...newest, ...current].slice(0, MAX_LOGS));
			break;
		}
		case 'trade':
			forvenLastTrade.set(data);
			if (typeof window !== 'undefined') {
				window.dispatchEvent(new CustomEvent('forven:event', { detail: data }));
			}
			break;

		case 'event':
		case 'task_queued':
		case 'task_status_changed':
		case 'task_completed':
		case 'task_failed':
		case 'strategy_transition':
		case 'strategy_promoted':
		case 'kill_switch_activated':
		case 'kill_switch_cleared':
		case 'approval_created':
		case 'approval_resolved':
		case 'certification_change':
		case 'mcp_session_opened':
		case 'notification':
		case 'risk_alert': {
			forvenRealtimeEvents.update((current) => {
				const merged = [data, ...current];
				return merged.slice(0, MAX_LOGS);
			});
			if (typeof window !== 'undefined') {
				window.dispatchEvent(new CustomEvent('forven:event', { detail: data }));
			}
			break;
		}
	}
}

function scheduleReconnect(): void {
	if (reconnectTimer !== null) return;
	const delay = Math.min(RECONNECT_BASE_MS * 2 ** reconnectAttempts, RECONNECT_MAX_MS);
	reconnectAttempts++;
	reconnectTimer = setTimeout(() => {
		reconnectTimer = null;
		connectForvenWs();
	}, delay * (0.5 + Math.random() * 0.5));
}

function attachSocketListeners(socket: WebSocket): void {
	let readyAt: number | null = null;
	let lastMessageAt = Date.now();
	let watchdog: ReturnType<typeof setTimeout> | null = null;

	function closeChannel(): void {
		if (ws !== socket) return;
		if (readyAt !== null && Date.now() - readyAt >= STABLE_CONNECTION_MS) reconnectAttempts = 0;
		detach?.();
		ws = null;
		clearSnapshot();
		scheduleReconnect();
		window.dispatchEvent(new CustomEvent('forven:disconnected'));
	}

	function abandon(): void {
		if (ws !== socket) return;
		closeChannel();
		try {
			socket.close();
		} catch {
			// A failed handshake may leave no closable transport.
		}
	}

	// One timer per socket. Bursts only update the timestamp, not the timer queue.
	function checkDeadline(): void {
		if (ws !== socket) return;
		const limit = readyAt === null ? START_TIMEOUT_MS : HEARTBEAT_TIMEOUT_MS;
		const remaining = lastMessageAt + limit - Date.now();
		if (remaining <= 0) abandon();
		else watchdog = setTimeout(checkDeadline, remaining);
	}

	function handlePayload(data: unknown, depth = 0): void {
		if (ws !== socket || !isPacket(data) || depth > 8) return;
		if (data.type === 'batch') {
			if (Array.isArray(data.messages)) {
				for (const message of data.messages) handlePayload(message, depth + 1);
			}
			return;
		}
		if (data.type === 'init') {
			if (!isPacket(data.data)) return;
			const daemon = data.data;
			clearFrame();
			forvenDaemonState.set(daemon);
			forvenLivePrices.set(isPacket(daemon.last_prices) ? marks(daemon.last_prices) : {});
			forvenPositionPnl.set(Array.isArray(data.positions) ? data.positions.filter(isPacket) : []);
			lastMessageAt = Date.now();
			if (readyAt === null) {
				readyAt = lastMessageAt;
				const reconnected = reconnectAttempts > 0;
				_wsConnected.set(true);
				window.dispatchEvent(new CustomEvent('forven:connected'));
				if (reconnected) window.dispatchEvent(new CustomEvent('forven:reconnected'));
			}
			return;
		}
		if (typeof data.type !== 'string') return;
		if (readyAt !== null) lastMessageAt = Date.now();
		if (data.type === 'ping') {
			try {
				socket.send(JSON.stringify({ type: 'pong', ts: data.ts ?? Date.now() }));
			} catch {
				abandon();
			}
			return;
		}
		handleEvent(data);
	}

	function onMessage(event: MessageEvent): void {
		if (ws !== socket || typeof event.data !== 'string') return;
		let data: unknown;
		try {
			data = JSON.parse(event.data);
		} catch {
			return;
		}
		handlePayload(data);
	}

	watchdog = setTimeout(checkDeadline, START_TIMEOUT_MS);
	socket.addEventListener('message', onMessage);
	socket.addEventListener('close', closeChannel);
	socket.addEventListener('error', abandon);
	detach = () => {
		if (watchdog !== null) clearTimeout(watchdog);
		socket.removeEventListener('message', onMessage);
		socket.removeEventListener('close', closeChannel);
		socket.removeEventListener('error', abandon);
		detach = null;
	};
}

export function connectForvenWs(): void {
	if (ws || reconnectTimer !== null || typeof window === 'undefined') return;
	try {
		// Resolve the current installation and credential afresh for every handshake.
		ws = new WebSocket(getForvenLiveWebSocketUrl(), liveProtocols());
	} catch {
		scheduleReconnect();
		return;
	}
	attachSocketListeners(ws);
}

export function disconnectForvenWs(): void {
	if (reconnectTimer !== null) clearTimeout(reconnectTimer);
	reconnectTimer = null;
	reconnectAttempts = 0;
	const socket = ws;
	ws = null;
	detach?.();
	clearSnapshot();
	forvenRealtimeLogs.set([]);
	forvenRealtimeEvents.set([]);
	if (socket) {
		try {
			socket.close();
		} catch {
			// Teardown has already cancelled listeners, queued frames and timers.
		}
		window.dispatchEvent(new CustomEvent('forven:disconnected'));
	}
}
