import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { ExecutionCheck } from '../lib/api/executionCheck';
import { executingEditWarning, explainCheck, settingChanges } from '../lib/utils/executionCheck';

const api = vi.hoisted(() => ({
	getExecutionCheck: vi.fn(),
	acceptExecutionBacktest: vi.fn(),
	restoreValidatedParams: vi.fn(),
}));
vi.mock('$lib/api/executionCheck', () => api);

import ExecutionCheckPanel from '../lib/components/strategy/ExecutionCheckPanel.svelte';

function check(overrides: Partial<ExecutionCheck> = {}): ExecutionCheck {
	return {
		strategy_id: 'S05665',
		stage: 'live_graduated',
		executing: true,
		executable: false,
		kind: 'params_changed',
		reason: 'Execution differs from its promotion backtest: parameters changed; revalidation required',
		accepted: { verified: true, result_id: 'S05665-manual-8dc9', scope: 'existing_live_execution', leverage: 1.3, params: {}, reason: null },
		changes: [{ key: 'execution_profile.leverage', validated: null, current: 2, kind: 'added' }],
		candidates: [
			{ result_id: 'S05665-manual-a5cf', created_at: '2026-09-29T19:53:25Z', start_date: '2024-12-23', end_date: '2025-12-31', trades: 36, total_return_pct: 0.0563, max_drawdown_pct: 0.0856, win_rate: 0.333, profit_factor: 1.25, sharpe: 1.14, leverage: 2 },
			{ result_id: 'S05665-manual-a6d6', created_at: '2026-09-29T19:48:16Z', start_date: '2023-01-01', end_date: '2025-12-31', trades: 172, total_return_pct: 0.21, max_drawdown_pct: 0.12, win_rate: 0.4, profit_factor: 1.3, sharpe: 1.0, leverage: 2 },
		],
		actions: { accept_backtest: true, restore: true, gauntlet: false },
		...overrides,
	};
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('execution check wording', () => {
	it('explains a live settings change and a paper promotion without evidence', () => {
		const live = explainCheck(check());
		expect(live.title).toBe('New live entries are blocked');
		expect(live.fix).toContain('Accept a backtest of the new settings');
		const paper = explainCheck(check({ stage: 'paper', kind: 'unverified' }));
		expect(paper.title).toBe('New paper entries are blocked');
		expect(paper.fix).toContain('Move it back to Gauntlet');
		expect(paper.fix).toContain('A Forge backtest alone does not verify paper');
		const loading = explainCheck(check({ kind: 'source_unavailable', changes: [], actions: { accept_backtest: false, restore: false, gauntlet: false } }));
		expect(loading.body).toContain('usually clears on its own');
	});

	it('lists what a save changes and warns only for trading strategies', () => {
		const current = { leverage: 1.3, sl_mult: 1.8 };
		const next = { leverage: 1.3, sl_mult: 1.8, execution_profile: { leverage: 2, fee_bps: 4.5 } };
		expect(settingChanges(current, next).map((change) => change.key)).toEqual(['execution_profile.fee_bps', 'execution_profile.leverage']);
		const warning = executingEditWarning({ strategyId: 'S05665', stage: 'live_graduated', current, next }) ?? '';
		expect(warning).toContain('S05665 trades LIVE');
		expect(warning).toContain('execution_profile.leverage: not set → 2');
		expect(warning).toContain('accept a backtest of the new settings as the live baseline');
		expect(executingEditWarning({ strategyId: 'S1', stage: 'paper', current, next })).toContain('move it back to Gauntlet');
		expect(executingEditWarning({ strategyId: 'S1', stage: 'quick_screen', current, next })).toBeNull();
		expect(executingEditWarning({ strategyId: 'S1', stage: 'live_graduated', current, next: current })).toBeNull();
	});
});

describe('ExecutionCheckPanel', () => {
	beforeEach(() => {
		api.getExecutionCheck.mockReset();
		api.acceptExecutionBacktest.mockReset();
		api.restoreValidatedParams.mockReset();
	});
	afterEach(() => cleanup());

	it('directs retained engine approvals to Operations and hides the individual actions', async () => {
		api.getExecutionCheck.mockResolvedValue(check({
			kind: 'engine_changed', pool_review: true, candidate_block: 'Review the shared pool in Operations.',
			changes: [], candidates: [], actions: { accept_backtest: false, restore: false, gauntlet: false },
		}));
		render(ExecutionCheckPanel, { strategyId: 'S05665', forgeHref: '/lab' });
		const link = await screen.findByRole('link', { name: /Review shared-pool replays/ });
		expect(link.getAttribute('href')).toBe('/pipeline#live-engine-review');
		expect(screen.queryByText(/Open the Forge/)).toBeNull();
		expect(screen.queryByTestId('execution-check-accept')).toBeNull();
		expect(api.acceptExecutionBacktest).not.toHaveBeenCalled();
	});

	it('distinguishes a missing stop from a report waiting for approval', async () => {
		api.getExecutionCheck.mockResolvedValue(check({
			kind: 'protective_stop_missing', changes: [], candidates: [],
			actions: { accept_backtest: false, restore: false, gauntlet: false },
		}));
		render(ExecutionCheckPanel, { strategyId: 'S05665' });
		const panel = await screen.findByTestId('execution-check');
		expect(panel.textContent).toContain('no protective stop price');
		expect(panel.textContent).toContain('Validate a fixed, trailing or ATR stop');
		expect(screen.queryByTestId('execution-check-accept')).toBeNull();
		expect(screen.queryByTestId('execution-check-restore')).toBeNull();
	});

	it('stays out of the way while the strategy can trade', async () => {
		api.getExecutionCheck.mockResolvedValue(check({ executable: true, kind: 'ok', reason: null, changes: [], candidates: [] }));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665' } });
		await flush();
		expect(screen.queryByTestId('execution-check')).toBeNull();
	});

	it('shows what changed and restores the validated settings with a recorded reason', async () => {
		api.getExecutionCheck.mockResolvedValue(check());
		api.restoreValidatedParams.mockResolvedValue(check({ executable: true, kind: 'ok', reason: null, changes: [], candidates: [] }));
		const changed = vi.fn();
		render(ExecutionCheckPanel, {
			props: { strategyId: 'S05665' },
			events: { changed: (event: CustomEvent<ExecutionCheck>) => changed(event.detail) },
		});
		await flush();
		expect(screen.getByText('New live entries are blocked')).toBeTruthy();
		expect(screen.getByTestId('execution-check-changes').textContent).toContain('execution_profile.leverage');

		await fireEvent.click(screen.getByTestId('execution-check-restore'));
		expect(screen.getByTestId('execution-check-restore-confirm').textContent).toContain('1.3× leverage');
		await fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
		await flush();
		expect(api.restoreValidatedParams).toHaveBeenCalledWith('S05665', 'Undo a settings change');
		expect(changed).toHaveBeenCalledTimes(1);
		expect(screen.queryByTestId('execution-check')).toBeNull();
	});

	it('accepts the backtest the operator picks, never one chosen for them silently', async () => {
		api.getExecutionCheck.mockResolvedValue(check());
		api.acceptExecutionBacktest.mockRejectedValueOnce(new Error('The backtest must contain actual completed trades'));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665' } });
		await flush();
		await fireEvent.click(screen.getByTestId('execution-check-accept'));
		const confirm = screen.getByTestId('execution-check-accept-confirm');
		expect(confirm.textContent).toContain('does not re-run the research gates');
		expect(confirm.textContent).toContain('36 trades');
		expect(confirm.textContent).toContain('172 trades');
		// Nothing is preselected, so accepting needs an explicit choice.
		expect((screen.getByRole('button', { name: 'Accept as live baseline' }) as HTMLButtonElement).disabled).toBe(true);
		await fireEvent.click(screen.getByDisplayValue('S05665-manual-a6d6'));
		await fireEvent.click(screen.getByRole('button', { name: 'Accept as live baseline' }));
		await flush();
		expect(api.acceptExecutionBacktest).toHaveBeenCalledWith('S05665', 'S05665-manual-a6d6', 'Accept the new settings for live trading');
		// A refusal from the server is shown, and the panel stays open.
		expect(screen.getByRole('alert').textContent).toContain('actual completed trades');
		expect(screen.getByTestId('execution-check-accept-confirm')).toBeTruthy();
	});

	it('points a paper strategy at the gauntlet with no accept button', async () => {
		api.getExecutionCheck.mockResolvedValue(check({
			stage: 'paper', kind: 'unverified', changes: [], candidates: [],
			accepted: { verified: false, result_id: null, scope: 'promotion', leverage: null, params: {}, reason: 'No workflow confirmation is bound to this promotion' },
			actions: { accept_backtest: false, restore: false, gauntlet: true },
		}));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665', forgeHref: '/lab/strategy/S05665' } });
		await flush();
		expect(screen.queryByTestId('execution-check-accept')).toBeNull();
		expect(screen.queryByTestId('execution-check-restore')).toBeNull();
		expect(screen.getByText('Open the Forge to move it back to Gauntlet').getAttribute('href')).toBe('/lab/strategy/S05665');
	});

	function reviewed() {
		const original = check();
		return check({
			kind: 'engine_changed', engine_version: 13, restore_review_id: 'b'.repeat(64),
			accepted: { ...original.accepted!, engine_version: 10 },
			candidates: [{
				...original.candidates[0], engine_version: 13, review_id: 'a'.repeat(64),
				evaluation_start: '2025-08-05T12:00:00Z', evaluation_end: '2025-12-31T20:00:00Z', scored_window: 'split',
				include_funding: true, funding_complete: true, funding_coverage_pct: 100, fee_bps: 4.5, slippage_bps: 1,
				initial_capital: 10000, trade_mode: 'long_only', total_return_pct: -0.00059,
			}],
		});
	}

	it('binds acceptance to the measured slice and the exact report the operator confirms', async () => {
		api.getExecutionCheck.mockResolvedValue(reviewed());
		api.acceptExecutionBacktest.mockResolvedValue(check({ executable: true }));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665' } });
		await flush();
		await fireEvent.click(screen.getByTestId('execution-check-accept'));
		const body = screen.getByTestId('execution-check-accept-confirm').textContent;
		for (const text of ['Held-out', '2025-08-05', '2025-12-31', '2024-12-23', '-0.059%', '4.5 bps', '1 bps', '100%', '10,000', 'Long only']) {
			expect(body).toContain(text);
		}
		await fireEvent.click(screen.getByRole('radio'));
		const submit = screen.getByRole('button', { name: 'Accept as live baseline' }) as HTMLButtonElement;
		expect(submit.disabled).toBe(true);
		await fireEvent.click(screen.getByRole('checkbox'));
		await fireEvent.click(submit);
		expect(api.acceptExecutionBacktest).toHaveBeenCalledWith('S05665', 'S05665-manual-a5cf', 'Accept the new settings for live trading', 'a'.repeat(64));
	});

	it('requires a fresh selection when a report with the same ID has changed', async () => {
		const changed = reviewed();
		changed.candidates[0].review_id = 'c'.repeat(64);
		api.getExecutionCheck.mockResolvedValueOnce(reviewed()).mockResolvedValueOnce(changed);
		const view = render(ExecutionCheckPanel, { props: { strategyId: 'S05665', refreshKey: 0 } });
		await flush();
		await fireEvent.click(screen.getByTestId('execution-check-accept'));
		await fireEvent.click(screen.getByRole('radio'));
		await view.rerender({ strategyId: 'S05665', refreshKey: 1 });
		await flush();
		expect(screen.queryByTestId('execution-check-accept-confirm')).toBeNull();
		await fireEvent.click(screen.getByTestId('execution-check-accept'));
		expect((screen.getByRole('radio') as HTMLInputElement).checked).toBe(false);
	});

	it('never offers unbound, old-engine, or server-blocked actions with the current API', async () => {
		const current = reviewed();
		current.candidates[0].engine_version = 12;
		current.restore_review_id = null;
		api.getExecutionCheck.mockResolvedValueOnce(current).mockResolvedValueOnce({
			...reviewed(), restore_block: 'Reconcile the open position.', candidate_block: 'Backfill the funding history.',
		});
		const view = render(ExecutionCheckPanel, { props: { strategyId: 'S05665', refreshKey: 0 } });
		await flush();
		expect(screen.queryByTestId('execution-check-restore')).toBeNull();
		expect(screen.queryByTestId('execution-check-accept')).toBeNull();
		await view.rerender({ strategyId: 'S05665', refreshKey: 1 });
		await flush();
		expect(screen.getByTestId('execution-check').textContent).toContain('Reconcile the open position.');
		expect(screen.getByTestId('execution-check').textContent).toContain('Backfill the funding history.');
		expect(screen.queryByTestId('execution-check-restore')).toBeNull();
		expect(screen.queryByTestId('execution-check-accept')).toBeNull();
	});

	it('clears stale controls on a failed refresh and lets the operator retry', async () => {
		api.getExecutionCheck.mockResolvedValueOnce(reviewed()).mockRejectedValueOnce(new Error('Offline')).mockResolvedValueOnce(reviewed());
		const view = render(ExecutionCheckPanel, { props: { strategyId: 'S05665', refreshKey: 1 } });
		await flush();
		await fireEvent.click(screen.getByTestId('execution-check-restore'));
		await view.rerender({ strategyId: 'S05665', refreshKey: 2 });
		await flush();
		expect(screen.queryByTestId('execution-check-restore-confirm')).toBeNull();
		expect(screen.getByTestId('execution-check-error').textContent).toContain('Offline');
		await fireEvent.click(screen.getByRole('button', { name: 'Retry check' }));
		await flush();
		expect(screen.getByTestId('execution-check-restore')).toBeTruthy();
	});

	it('ignores a late restore for another strategy and submits its original review', async () => {
		let complete!: (value: ExecutionCheck) => void;
		api.getExecutionCheck.mockResolvedValueOnce(reviewed()).mockResolvedValueOnce(check({ strategy_id: 'S09999', kind: 'source_changed' }));
		api.restoreValidatedParams.mockReturnValue(new Promise<ExecutionCheck>((resolve) => { complete = resolve; }));
		const changed = vi.fn();
		const view = render(ExecutionCheckPanel, { props: { strategyId: 'S05665' }, events: { changed } });
		await flush();
		await fireEvent.click(screen.getByTestId('execution-check-restore'));
		await fireEvent.click(screen.getByRole('checkbox'));
		await fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
		expect(api.restoreValidatedParams).toHaveBeenCalledWith('S05665', 'Undo a settings change', 'b'.repeat(64));
		await view.rerender({ strategyId: 'S09999' });
		await flush();
		complete(check({ executable: true, kind: 'ok' }));
		await flush();
		expect(changed).not.toHaveBeenCalled();
		expect(screen.getByTestId('execution-check').textContent).toContain('code changed');
	});

	it('explains an automatic paper recheck, including the next action, without prescribing a demotion', async () => {
		api.getExecutionCheck.mockResolvedValue(check({
			stage: 'paper', kind: 'engine_changed', actions: { gauntlet: true, restore: false, accept_backtest: false },
			paper_revalidation: { status: 'retry', strategy_id: 'S05665', action: 'Keep paper enabled.', message: 'Waiting for hourly candles.',
				attempts: 2, next_attempt_at: '2026-12-30T02:00:00Z', reason_code: 'data', updated_at: '2026-12-29T00:00:00Z', result_id: null },
		}));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665', forgeHref: '/lab/strategy/S05665' } });
		await flush();
		const text = screen.getByTestId('execution-check').textContent;
		expect(text).toContain('Waiting for hourly candles.');
		expect(text).toContain('Keep paper enabled.');
		expect(text).toContain('2026-12-30');
		expect(text).not.toMatch(/move it back/i);
		expect(screen.getByRole('button', { name: 'Refresh check' })).toBeTruthy();
	});

	it('shows a paper retry waiting on Manual mode without presenting its saved retry time', async () => {
		api.getExecutionCheck.mockResolvedValue(check({
			stage: 'paper', kind: 'engine_changed', changes: [], candidates: [],
			actions: { gauntlet: true, restore: false, accept_backtest: false },
			paper_revalidation: {
				strategy_id: 'S05665', status: 'retry', reason_code: 'runtime',
				message: 'The engine changed after paper admission.',
				action: 'Manual mode pauses automatic paper rechecks. Review System mode in Settings → Automation.',
				attempts: 1, next_attempt_at: '2026-12-30T02:00:00Z', automatic_paused: true,
				updated_at: '2026-12-29T00:00:00Z', result_id: null,
			},
		}));
		render(ExecutionCheckPanel, { props: { strategyId: 'S05665', forgeHref: '/lab/strategy/S05665' } });
		expect(await screen.findByText(/Manual mode pauses automatic paper rechecks/)).toBeVisible();
		expect(screen.getByRole('link', { name: 'View the revalidation queue' })).toHaveAttribute('href', '/pipeline#paper-rechecks');
		expect(screen.queryByText(/Next attempt|Open the Forge/)).toBeNull();
	});
});
