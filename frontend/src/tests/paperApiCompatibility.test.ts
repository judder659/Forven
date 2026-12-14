import { setLiveNotionalCeiling } from '$lib/api/forven';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import {
	adjustPaperStopLoss,
	adjustPaperTakeProfit,
	closePaperPosition,
	createPaperSession,
	deletePaperSession,
	flipPaperPosition,
	getPaperWebSocketUrl,
	openManualPaperPosition,
	partialClosePaperPosition,
	replayPause,
	replayPlay,
	replayReset,
	replaySeek,
	replaySetSpeed,
	replayStep,
	setPaperAutoManagement,
	startPaperSession,
	stopPaperSession,
	updatePaperSession,
} from '../lib/api/paper';

const mockFetch = vi.fn();
globalThis.fetch = mockFetch as unknown as typeof fetch;

describe('paper compatibility API client', () => {
	beforeEach(() => {
		mockFetch.mockReset();
	});

	it('rejects unsupported standalone session mutations before fetch', async () => {
		await expect(createPaperSession('Strategy', 'BTC/USDT')).rejects.toThrow('not supported');
		await expect(updatePaperSession('compat:strategy:S00001', { symbol: 'ETH/USDT' })).rejects.toThrow('not supported');
		await expect(startPaperSession('compat:strategy:S00001')).rejects.toThrow('not supported');
		await expect(stopPaperSession('compat:strategy:S00001')).rejects.toThrow('not supported');
		await expect(deletePaperSession('compat:strategy:S00001')).rejects.toThrow('not supported');

		expect(mockFetch).not.toHaveBeenCalled();
	});

	it('issues POST requests for manual position controls', async () => {
		const okSession = { ok: true, json: () => Promise.resolve({ id: 'compat:strategy:S00001' }) };
		mockFetch.mockResolvedValue(okSession);
		const sessionId = 'compat:strategy:S00001';
		const cases: Array<[Promise<unknown>, string]> = [
			[closePaperPosition(sessionId, 'done'), '/paper/sessions/compat:strategy:S00001/close-position'],
			[partialClosePaperPosition(sessionId, { pct: 50 }), '/paper/sessions/compat:strategy:S00001/partial-close'],
			[openManualPaperPosition(sessionId, { direction: 'long', size: 1 }), '/paper/sessions/compat:strategy:S00001/open-position'],
			[adjustPaperStopLoss(sessionId, 100), '/paper/sessions/compat:strategy:S00001/position/stop-loss'],
			[adjustPaperTakeProfit(sessionId, 200), '/paper/sessions/compat:strategy:S00001/position/take-profit'],
			[flipPaperPosition(sessionId), '/paper/sessions/compat:strategy:S00001/flip'],
			[setPaperAutoManagement(sessionId, true), '/paper/sessions/compat:strategy:S00001/position/auto-management'],
		];

		await Promise.all(cases.map(([promise]) => promise));

		const requested = mockFetch.mock.calls.map((call) => String(call[0]));
		const methods = mockFetch.mock.calls.map((call) => (call[1] as RequestInit)?.method);
		for (const [, path] of cases) {
			expect(requested.some((url) => url.endsWith(path))).toBe(true);
		}
		expect(methods.every((method) => method === 'POST')).toBe(true);
	});

	it('attaches the reviewed account to every desk write', async () => {
		const scope = 'a'.repeat(64);
		const sid = 'compat:strategy:S00001';
		mockFetch.mockResolvedValue({ ok: true, json: async () => ({ id: sid }) });
		await Promise.all([
			closePaperPosition(sid, undefined, scope),
			partialClosePaperPosition(sid, { pct: 50 }, scope),
			openManualPaperPosition(sid, { direction: 'long', size: 1 }, scope),
			adjustPaperStopLoss(sid, 100, scope),
			adjustPaperTakeProfit(sid, 200, scope),
			flipPaperPosition(sid, scope),
			setPaperAutoManagement(sid, true, scope),
			setLiveNotionalCeiling('S00001', 1000, scope),
		]);
		expect(mockFetch.mock.calls).toHaveLength(8);
		for (const [, init] of mockFetch.mock.calls) {
			expect((init.headers as Headers).get('X-Forven-Account-Scope')).toBe(scope);
		}
	});

	it('sends the exact leg review on all existing position actions', async () => {
		const sid = 'compat:strategy:S00001';
		const review = '9'.repeat(64);
		mockFetch.mockResolvedValue({ ok: true, json: async () => ({ id: sid }) });
		await Promise.all([
			closePaperPosition(sid, undefined, 'paper', review),
			partialClosePaperPosition(sid, { pct: 50 }, 'paper', review),
			adjustPaperStopLoss(sid, 100, 'paper', review),
			adjustPaperTakeProfit(sid, 200, 'paper', review),
			flipPaperPosition(sid, 'paper', review),
			setPaperAutoManagement(sid, true, 'paper', review),
		]);
		expect(mockFetch.mock.calls).toHaveLength(6);
		for (const [, init] of mockFetch.mock.calls) {
			expect((init.headers as Headers).get('X-Forven-Position-Review')).toBe(review);
			expect((init.headers as Headers).get('X-Forven-Account-Scope')).toBe('paper');
		}
	});

	it('reuses the manual-open idempotency key after an ambiguous response', async () => {
		const sessionId = 'compat:strategy:S00002';
		const options = { direction: 'long' as const, size: 1, stopLossPrice: 95 };
		mockFetch
			.mockRejectedValueOnce(new TypeError('Failed to fetch'))
			.mockResolvedValueOnce({
				ok: true,
				json: () => Promise.resolve({ id: sessionId }),
			});

		await expect(openManualPaperPosition(sessionId, options)).rejects.toThrow(
			'operation may have completed',
		);
		await openManualPaperPosition(sessionId, options);

		const firstHeaders = (mockFetch.mock.calls[0][1] as RequestInit).headers as Headers;
		const secondHeaders = (mockFetch.mock.calls[1][1] as RequestInit).headers as Headers;
		expect(firstHeaders.get('Idempotency-Key')).toBeTruthy();
		expect(secondHeaders.get('Idempotency-Key')).toBe(firstHeaders.get('Idempotency-Key'));
	});

	it('rejects unsupported replay controls before fetch', async () => {
		await expect(replayStep('compat:strategy:S00001')).rejects.toThrow('not supported');
		await expect(replaySeek('compat:strategy:S00001', 4)).rejects.toThrow('not supported');
		await expect(replayPlay('compat:strategy:S00001')).rejects.toThrow('not supported');
		await expect(replayPause('compat:strategy:S00001')).rejects.toThrow('not supported');
		await expect(replaySetSpeed('compat:strategy:S00001', 2)).rejects.toThrow('not supported');
		await expect(replayReset('compat:strategy:S00001')).rejects.toThrow('not supported');

		expect(mockFetch).not.toHaveBeenCalled();
	});

	it('does not advertise a paper websocket URL for compatibility sessions', () => {
		expect(() => getPaperWebSocketUrl('compat:strategy:S00001')).toThrow('not supported');
	});
});
