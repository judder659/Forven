import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
	commandResearchMission, createResearchMission, getMissionEvents, getMissionExperiment,
	getResearchMission, listResearchMissions, type MissionDraft,
} from '$lib/api/researchMissions';
import { getExperimentReview, getReviewEvents, requestExperimentReview, respondToReview } from '$lib/api/researchReviews';
import { money, readLimits, signed } from '$lib/components/agents/missions/display';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(),
	fetchApi: request,
}));

beforeEach(() => { request.mockReset(); });

describe('directed mission client', () => {
	it('issues only reads for history including an opaque cursor', async () => {
		await listResearchMissions();
		await listResearchMissions('awaiting_decision', 'a+b=/&', 12);
		await getResearchMission('A-B_1');
		await getMissionExperiment('E1');
		await getMissionEvents('A-B_1', 's&limit=1', 20);
		await getReviewEvents('E1');
		await getReviewEvents('E1', 's&limit=1');
		expect(request.mock.calls).toEqual([
			['/research/missions?limit=25'],
			['/research/missions?limit=12&state=awaiting_decision&cursor=a%2Bb%3D%2F%26'],
			['/research/missions/A-B_1'],
			['/research/experiments/E1'],
			['/research/missions/A-B_1/events?limit=20&cursor=s%26limit%3D1'],
			['/research/experiments/E1/reviews/events'],
			['/research/experiments/E1/reviews/events?cursor=s%26limit%3D1'],
		]);
	});

	it('rejects malformed IDs before asking the shared client to send a request', () => {
		for (const invalid of ['', '.', '..', 'name?', 'x%2Fy', 'a/b', 'a#b', 'a b', 'a'.repeat(129)]) {
			expect(() => getResearchMission(invalid)).toThrow();
			expect(() => getMissionExperiment(invalid)).toThrow();
			expect(() => getExperimentReview(invalid)).toThrow();
			expect(() => getReviewEvents(invalid)).toThrow();
			expect(() => requestExperimentReview(invalid, {
				action: 'request', command_id: 'a', expected_version: 0, packet_digest: 'd', max_tokens: 16, max_cost_microusd: 0, reason: 'Check',
			})).toThrow();
			expect(() => respondToReview(invalid, {
				action: 'respond', objection_id: 'o', command_id: 'a', expected_version: 1, reason: 'Check', evidence_ids: ['E1'],
			})).toThrow();
			expect(() => getMissionEvents(invalid)).toThrow();
			expect(() => commandResearchMission(invalid, { action: 'start', command_id: 'command1', expected_version: 1 })).toThrow();
		}
		expect(request).not.toHaveBeenCalled();
	});

	it('preserves versioned review requests and typed response citations on distinct routes', async () => {
		const body = {
			action: 'request' as const, command_id: 'A', expected_version: 0, packet_digest: 'd', max_tokens: 16,
			max_cost_microusd: 0, reason: 'Check',
		};
		const reply = {
			action: 'respond' as const, objection_id: 'O1', command_id: 'B', expected_version: 1, reason: 'Check', evidence_ids: ['E1'],
		};
		const readback = { ...reply, action: 'ask_author' as const, command_id: 'C', evidence_ids: ['E2', 'E1'] };
		await getExperimentReview('E1');
		await requestExperimentReview('E1', body);
		await respondToReview('R1', readback);
		request.mockRejectedValue(new TypeError('lost response'));
		await expect(respondToReview('R1', reply)).rejects.toThrow();
		expect(request.mock.calls).toEqual([
			['/research/experiments/E1/reviews'],
			['/research/experiments/E1/reviews', { method: 'POST', body: JSON.stringify(body) }],
			['/research/reviews/R1/responses', { method: 'POST', body: JSON.stringify(readback) }],
			['/research/reviews/R1/responses', { method: 'POST', body: JSON.stringify(reply) }],
		]);
	});

	it('preserves caller-supplied keys and never retries lost writes on its own', async () => {
		const draft: MissionDraft = {
			submission_id: 'first-submit', objective: 'Compare the filter.', market: 'BTC/USDT', timeframe: '4h',
			source: 'synthetic', rule_digest: 'a'.repeat(64),
			limits: { max_experiments: 1, max_tokens: 16, max_cost_microusd: 0, deadline: '2030-12-01T12:30:45Z' },
		};
		const command = { action: 'pause' as const, expected_version: 5, command_id: 'first-pause' };
		request.mockRejectedValue(new TypeError('lost reply'));
		await expect(createResearchMission(draft)).rejects.toThrow();
		await expect(commandResearchMission('M1', command)).rejects.toThrow();
		expect(request.mock.calls).toEqual([
			['/research/missions', { method: 'POST', body: JSON.stringify(draft) }],
			['/research/missions/M1/commands', { method: 'POST', body: JSON.stringify(command) }],
		]);
	});

	it('keeps the UTC deadline, microdollars, percentage points and explicit zero exact', () => {
		const later = new Date(Date.now() + 60_000).toISOString();
		const limits = readLimits(1, 0, '0.000001', later.slice(0, -1));
		expect(limits).toEqual({ max_experiments: 1, max_tokens: 0, max_cost_microusd: 1, deadline: later });
		expect(readLimits(2, 100_000, '0', later).max_cost_microusd).toBe(0);
		expect(readLimits(2, 100_000, '999.999999', later).max_cost_microusd).toBe(999_999_999);
		expect(money(null)).toBe('Unconfirmed');
		expect(money(0)).toBe('$0.00');
		expect(money(1)).toBe('$0.000001');
		expect(signed(0.8, '%')).toBe('+0.8%');
		expect(signed(-0.3, ' pp')).toBe('-0.3 pp');
		expect(signed(null, '%')).toBe('Unavailable');
	});

	it('refuses missing, malformed or excessive limits without rounding a request up', () => {
		const later = new Date(Date.now() + 60_000).toISOString();
		for (const usd of ['', ' ', '.', '1,000', '1.0000001', '1000.000001', '1e2', '-1', 'NaN']) {
			expect(() => readLimits(1, 16, usd, later)).toThrow();
		}
		for (const end of ['', 'bad date', '2020-01-30', new Date(Date.now() + 31 * 86_400_000).toISOString()]) {
			expect(() => readLimits(1, 16, '10', end)).toThrow();
		}
		expect(() => readLimits(0, 1, '0', later)).toThrow();
		expect(() => readLimits(1.5, 10, '0', later)).toThrow();
		expect(() => readLimits(2, NaN, '0', later)).toThrow();
		expect(() => readLimits(2, 100_000_001, '0', later)).toThrow();
	});
});
