import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getHoldoutSummary: vi.fn(),
	submitHoldout: vi.fn(),
}));

vi.mock('$lib/api/backtesting', () => ({
	getHoldoutSummary: api.getHoldoutSummary,
	submitHoldout: api.submitHoldout,
}));

import HoldoutTile from '../lib/components/robustness/HoldoutTile.svelte';

async function settle(): Promise<void> {
	for (let i = 0; i < 4; i += 1) {
		await Promise.resolve();
		await tick();
	}
}

describe('HoldoutTile', () => {
	let target: HTMLDivElement;
	let app: ReturnType<typeof mount> | null = null;

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
		api.getHoldoutSummary.mockReset();
		api.submitHoldout.mockReset();
	});

	afterEach(() => {
		if (app) unmount(app);
		app = null;
		target.remove();
	});

	it('renders nothing while the research holdout is off', async () => {
		api.getHoldoutSummary.mockResolvedValue({ enabled: false, cutoff: null, state: 'off' });
		app = mount(HoldoutTile, { target, props: { strategyId: 'S1' } });
		await settle();
		expect(target.querySelector('[data-testid="holdout-tile"]')).toBeNull();
	});

	it('holds research on an invalid cutoff and never offers a new draw', async () => {
		api.getHoldoutSummary.mockResolvedValue({
			enabled: true, cutoff: null, state: 'configuration_hold', reason: 'Verify the protected cutoff.',
			latest: { result_id: 'old', result: { verdict: 'PASS', out_of_sample: { total_return_pct: 0.78 } } },
		});
		app = mount(HoldoutTile, { target, props: { strategyId: 'S1' } });
		await settle();
		expect(target.textContent).toContain('CHECK SETTINGS');
		expect(target.textContent).toContain('Verify the protected cutoff.');
		expect(target.textContent).not.toMatch(/78.0%|PASSED|FAILED|OFF/);
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
		expect(api.submitHoldout).not.toHaveBeenCalled();
	});

	it('keeps the test sealed in a supervised paper session', async () => {
		api.getHoldoutSummary.mockResolvedValue({
			enabled: true, cutoff: '2026-01-01', paper_mode: 'enforce', holdout_stage: 'live', state: 'read_only',
		});
		app = mount(HoldoutTile, { target, props: { strategyId: 'S1' } });
		await settle();
		expect(target.textContent).toContain('SEALED');
		expect(target.textContent).toContain('before live trading');
		expect(target.textContent).toContain('original profile');
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
		expect(api.submitHoldout).not.toHaveBeenCalled();
	});

	it('shows a failed one-shot verdict with its reasons', async () => {
		api.getHoldoutSummary.mockResolvedValue({
			enabled: true,
			cutoff: '2026-01-01T00:00:00+00:00',
			paper_mode: 'enforce',
			max_family_shots: 3,
			state: 'fail',
			result_id: 'R1',
			latest: {
				result_id: 'R1',
				status: 'succeeded',
				result: {
					verdict: 'FAIL',
					verdict_reasons: ['lost money on the held-back period (-4.2%)'],
					held_back: { start: '2026-01-01T00:00:00+00:00', end: '2026-09-24T23:00:00+00:00' },
					out_of_sample: { total_trades: 17, total_return_pct: -0.042 },
					baseline_hurdle: { alpha_pct: -6.1 },
					family: 'donchian',
					family_shot: 2,
				},
			},
		});
		app = mount(HoldoutTile, { target, props: { strategyId: 'S1' } });
		await settle();

		const text = target.querySelector('[data-testid="holdout-tile"]')?.textContent ?? '';
		expect(text).toContain('FAILED');
		expect(text).toContain('research data ends 2026-01-01');
		expect(text).toContain('-4.2%');
		expect(text).toContain("'donchian' family shot 2 of 3");
		expect(target.querySelector('[data-testid="holdout-reasons"]')?.textContent).toContain('lost money');
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
	});

	it('offers to run the test only while it is due', async () => {
		api.getHoldoutSummary
			.mockResolvedValueOnce({ enabled: true, cutoff: '2026-01-01T00:00:00+00:00', paper_mode: 'enforce', state: 'missing' })
			.mockResolvedValueOnce({ enabled: true, cutoff: '2026-01-01T00:00:00+00:00', paper_mode: 'enforce', state: 'running', result_id: 'R2' });
		api.submitHoldout.mockResolvedValue({ state: 'running', result_id: 'R2' });
		app = mount(HoldoutTile, { target, props: { strategyId: 'S2' } });
		await settle();

		const button = target.querySelector('[data-testid="holdout-run"]') as HTMLButtonElement;
		expect(button).not.toBeNull();
		button.click();
		await settle();

		expect(api.submitHoldout).toHaveBeenCalledWith('S2');
		expect(target.textContent).toContain('RUNNING');
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
	});

	it('explains why an earlier draw needs review and offers no second attempt', async () => {
		api.getHoldoutSummary.mockResolvedValue({
			enabled: true, cutoff: '2026-01-01', paper_mode: 'enforce', holdout_stage: 'live',
			state: 'review', reason: 'The original test used a different backtest engine.', result_id: 'H-1',
			latest: { result_id: 'H-1', result: { verdict: 'PASS', out_of_sample: { total_return_pct: 0.85 } } },
		});
		app = mount(HoldoutTile, { target, props: { strategyId: 'S3' } });
		await settle();
		expect(target.textContent).toContain('OPERATOR REVIEW');
		expect(target.textContent).toContain('before live trading');
		expect(target.textContent).toContain('different backtest engine');
		expect(target.textContent).toContain('H-1');
		expect(target.textContent).not.toMatch(/85.0%|PASSED|FAILED/);
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
		expect(api.submitHoldout).not.toHaveBeenCalled();
	});

	it('recovers a lost submission response by checking the original record', async () => {
		api.getHoldoutSummary
			.mockResolvedValueOnce({ enabled: true, holdout_stage: 'paper', state: 'missing' })
			.mockResolvedValueOnce({ enabled: true, holdout_stage: 'paper', state: 'pass' });
		api.submitHoldout.mockRejectedValue(new Error('Connection interrupted'));
		app = mount(HoldoutTile, { target, props: { strategyId: 'S4' } });
		await settle();
		expect(target.textContent).toContain('checks for paper trading');
		target.querySelector<HTMLButtonElement>('[data-testid="holdout-run"]')?.click();
		await settle();
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('Connection interrupted');
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
		target.querySelector<HTMLButtonElement>('[role="alert"] button')?.click();
		await settle();
		expect(target.textContent).toContain('PASSED');
		expect(api.submitHoldout).toHaveBeenCalledTimes(1);
	});

	it('requires status verification after an accepted one-shot submission loses its follow-up read', async () => {
		api.getHoldoutSummary.mockResolvedValueOnce({ enabled: true, state: 'missing' })
			.mockRejectedValueOnce(new Error('Status unavailable'))
			.mockResolvedValueOnce({ enabled: true, state: 'pass' });
		api.submitHoldout.mockResolvedValueOnce({ status: 'queued' });
		app = mount(HoldoutTile, { target, props: { strategyId: 'S6' } });
		await settle();
		target.querySelector<HTMLButtonElement>('[data-testid="holdout-run"]')?.click();
		await settle();
		expect(target.querySelector('[data-testid="holdout-run"]')).toBeNull();
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('Status unavailable');
		target.querySelector<HTMLButtonElement>('[role="alert"] button')?.click();
		await settle();
		expect(target.textContent).toContain('PASSED');
		expect(api.submitHoldout).toHaveBeenCalledExactlyOnceWith('S6');
	});

	it('checks only an active running test and stops after a verdict', async () => {
		vi.useFakeTimers();
		try {
			api.getHoldoutSummary
				.mockResolvedValueOnce({ enabled: true, state: 'running' })
				.mockResolvedValueOnce({ enabled: true, state: 'fail' });
			app = mount(HoldoutTile, { target, props: { strategyId: 'S5' } });
			await settle();
			expect(target.textContent).toContain('RUNNING');
			await vi.advanceTimersByTimeAsync(5000);
			await settle();
			expect(target.textContent).toContain('FAILED');
			await vi.advanceTimersByTimeAsync(30000);
			expect(api.getHoldoutSummary).toHaveBeenCalledTimes(2);
		} finally {
			vi.useRealTimers();
		}
	});
});
