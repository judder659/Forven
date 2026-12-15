import { describe, expect, it } from 'vitest';
import { baselineEligible, localReturnPath, validReportId } from '$lib/utils/strategyContainer/reportLink';

const page = new URL('http://localhost:8003/lab/strategy/S1');
describe('Strategy report links', () => {
	it.each(['//evil.test', '/\\evil.test', '/.//evil.test', '/%2fhost', 'https://evil.test/abc', 'javascript:alert(1)', 'http://localhost:8004/data'])('rejects non-local or ambiguous return path %s', (value) => {
		expect(localReturnPath(value, page)).toBe('/lab');
	});
	it('preserves filters in same-origin destinations', () => {
		const path = '/lab?symbol=BTC%2FUSDT&tab=history&page=3#strategy';
		expect(localReturnPath(path, page)).toBe(path);
		expect(localReturnPath(page.origin + path, page)).toBe(path);
	});
	it.each(['.', '..', '../other', '%2fpath', 'foo?refresh=1', 'a#fragment', 'a/b', 'a\\b', '', ' a'])('rejects unsafe run ID %s', (id) => {
		expect(validReportId(id)).toBe(false);
	});
});

describe('Backtest baseline eligibility', () => {
	it('recognizes a successful canonical backtest and pre-status legacy rows', () => {
		expect(baselineEligible({})).toBe(true);
		for (const status of ['succeeded', 'success', 'pass', 'passed', 'done', 'completed', 'complete']) {
			expect(baselineEligible({ result_type: 'backtest', config: { status: status.toUpperCase() } })).toBe(true);
		}
	});
	it('keeps validation-only, pending, failed, trashed and experimental runs out of evidence', () => {
		for (const row of [
			{ result_type: 'holdout' }, { result_type: 'example' }, { result_type: 'walk_forward' },
			{ deleted_at: '2026-01-01' }, { config: { what_if: true } }, { config: { offline_example: true } },
			{ config: { status: 'failed' }, metrics: { status: 'ok' } },
			{ config: { status: 'completed' }, metrics: { status: 'running' } },
			{ config: { error: 'no data' } }, { metrics: { error: 'interrupted' } },
		]) expect(baselineEligible(row)).toBe(false);
	});
});
