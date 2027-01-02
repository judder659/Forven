import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PipelineExplainStrategy } from '$lib/api/lifecycle';
import StrategyPeek from '$lib/components/forge/StrategyPeek.svelte';
import GauntletStatusCard from '$lib/components/robustness/GauntletStatusCard.svelte';
import { ApiOutcomeUnknownError } from '$lib/api/core';
import { parseManagerRow } from '$lib/utils/strategy';

const api = vi.hoisted(() => ({ status: vi.fn(), approvals: vi.fn(), retry: vi.fn() }));
vi.mock('$lib/api/gauntlet', () => ({ retryGauntletStep: api.retry }));
vi.mock('$lib/api/lifecycle', () => ({ getGauntletStatus: api.status }));
vi.mock('$lib/api/forven', () => ({ getApprovals: api.approvals }));

const report = {
	ok: true, strategy_id: 'S1', stage: 'gauntlet', status: 'gauntlet',
	ready_for_paper: false, pending_paper_approval_id: null,
	composite_robustness_score: 99.9, min_robustness_score: 60,
	tests_total: 5, tests_completed: 1, tests_passed: 1,
	required_tests: ['walk_forward', 'parameter_jitter'], missing_required: ['walk_forward'],
	tests: { parameter_jitter: { status: 'passed', verdict: 'PASS' } },
};
const card = () => render(GauntletStatusCard, { props: { strategyId: 'S1', stage: 'gauntlet', pollIntervalMs: 0 } });

describe('Gauntlet status evidence and approvals', () => {
	beforeEach(() => {
		api.status.mockReset();
		api.retry.mockReset();
		api.approvals.mockReset().mockResolvedValue([]);
	});
	afterEach(cleanup);

	it('distinguishes missing measurements from verified inapplicability', async () => {
		api.status.mockResolvedValue({ ...report,
			cost_coverage: { status: 'unavailable', coverage: null, reason: 'missing_average_trade' },
			portfolio_fit: { status: 'not_applicable', reason: 'empty_peer_set',
				side_expectancy: { status: 'error', bidirectional: true, verdict: null } }
		});
		card();
		expect((await screen.findByTestId('gauntlet-cost-coverage')).textContent).toContain('Gross cost coverage unavailable');
		expect(screen.getByTestId('gauntlet-portfolio-fit').textContent).toContain('No eligible peers');
		expect(screen.getByTestId('gauntlet-side-balance').textContent).toContain('Evidence lookup failed');
		expect(screen.queryByText('Balanced')).toBeNull();
	});

	it('reports net and gross units, partial peer coverage and side returns', async () => {
		api.status.mockResolvedValue({ ...report,
			cost_coverage: { coverage: 2, round_trip_cost: .0013, avg_trade_pct: .0013, verdict: 'PASS' },
			portfolio_fit: { status: 'unavailable', max_peer_corr: .2, peer_count: 2, matched_peer_count: 1,
				side_expectancy: { status: 'measured', bidirectional: true, verdict: 'FAIL', short: { trades: 28, return_pct: -.05 } } }
		});
		card();
		const gross = await screen.findByTestId('gauntlet-cost-coverage');
		expect(gross.title).toContain('Gross average trade covers 2.00x the 0.13% reference cost');
		expect(gross.textContent).toContain('+0.13% net/trade');
		expect(screen.getByTestId('gauntlet-portfolio-fit').textContent).toContain('1 of 2 peers matched');
		expect(screen.getByTestId('gauntlet-side-balance').textContent).toContain('28t −5.0%');
	});

	it('only retries an ended review on an explicit click and checks for the new approval', async () => {
		api.status.mockResolvedValueOnce({
			...report, ready_for_paper: true, promotion_reason: 'Paper approval #27 was denied.',
			paper_review_retry: { step_id: 'gate-4', approval_id: 27, decision: 'denied', confirmation_id: 'C1' }
		}).mockResolvedValue({ ...report, pending_paper_approval_id: 28 });
		api.retry.mockResolvedValue({ ok: true });
		card();
		const request = await screen.findByRole('button', { name: 'Request new paper review' });
		expect(api.retry).not.toHaveBeenCalled();
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
		await fireEvent.click(request);
		expect(api.retry).toHaveBeenCalledExactlyOnceWith('gate-4');
		expect((await screen.findByTestId('gauntlet-approval-pending')).textContent).toContain('#28');
	});

	it('leaves a rejected review retry visibly blocked', async () => {
		api.status.mockResolvedValue({
			...report, stage: 'gauntlet', promotion_reason: 'Paper approval #27 expired.',
			paper_review_retry: { step_id: 'gate-4', approval_id: 27, decision: 'expired', confirmation_id: 'C1' }
		});
		api.retry.mockResolvedValue({ ok: false });
		card();
		await fireEvent.click(await screen.findByRole('button', { name: 'Request new paper review' }));
		expect(await screen.findByText(/gate could not be queued/)).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
	});

	it('checks the current approval once after the retry response is lost', async () => {
		api.status.mockResolvedValueOnce({
			...report, promotion_reason: 'Paper approval #27 expired.',
			paper_review_retry: {
				step_id: 'gate-4', approval_id: 27, decision: 'expired', confirmation_id: 'C1', updated_at: 'v1',
			},
		}).mockResolvedValue({ ...report, pending_paper_approval_id: 28 });
		api.retry.mockRejectedValue(new ApiOutcomeUnknownError('POST', '/gauntlet/retry'));
		card();
		await fireEvent.click(await screen.findByRole('button', { name: 'Request new paper review' }));
		expect((await screen.findByTestId('gauntlet-approval-pending')).textContent).toContain('#28');
		expect(api.retry).toHaveBeenCalledExactlyOnceWith('gate-4', 'v1');
		expect(api.status).toHaveBeenCalledTimes(2);
	});

	it.each([
		['restart_screen', 'Restart with fresh history'],
		['retry_gate', 'Recheck paper gate'],
	])('only retries the specific operator hold on request for %s', async (action, label) => {
		api.status.mockResolvedValueOnce({
			...report, workflow_status: 'blocked_operator',
			operator_recovery: { step_id: 'gate-9', action, updated_at: '2026-12-17T00:01:00+00:00', message: 'Wait for fresh dates.' }
		}).mockResolvedValue(report);
		api.retry.mockResolvedValue({ ok: true });
		card();
		const request = await screen.findByRole('button', { name: label });
		expect(api.retry).not.toHaveBeenCalled();
		await fireEvent.click(request);
		expect(api.retry).toHaveBeenCalledExactlyOnceWith('gate-9', '2026-12-17T00:01:00+00:00');
		await waitFor(() => expect(screen.queryByTestId('gauntlet-recovery')).toBeNull());
	});

	it('explains removed results without offering an early retry', async () => {
		api.status.mockResolvedValue({
			...report, workflow_status: 'blocked_operator',
			operator_recovery: { step_id: 'gate-9', action: null, message: 'Restore the removed validation.' }
		});
		card();
		expect((await screen.findByTestId('gauntlet-recovery')).textContent).toContain('Restore the removed validation.');
		expect(screen.queryByRole('button', { name: /Recheck paper gate|Restart with fresh history/i })).toBeNull();
		expect(api.retry).not.toHaveBeenCalled();
	});

	it('shows how the discarded discovery comparisons affect confidence', async () => {
		api.status.mockResolvedValue({
			...report, deflated_sharpe: {
				dsr: 0.59, n_trials: 43, n_trials_base: 13, swarm_cluster_attempts: 1, discovery_trials: 18
			}
		});
		card();
		const score = await screen.findByTestId('gauntlet-dsr');
		expect(score.textContent).toContain('43 trials · 13 opt × 2 swarm + 17 discovery');
		expect(score.title).toContain('initial screen compared 18');
	});

	it.each([
		[0, 0, 1, 14, '13 opt + 1 preview trial'],
		[18, 1, 3, 46, '13 opt × 2 swarm + 17 discovery + 3 preview trials']
	] as const)('accounts for prior preview trials with %s screen comparisons', async (discovery, swarm, previews, total, breakdown) => {
		api.status.mockResolvedValue({
			...report, deflated_sharpe: {
				dsr: 0.52, n_trials: total, n_trials_base: 13, swarm_cluster_attempts: swarm,
				discovery_trials: discovery, preview_trials: previews
			}
		});
		card();
		const score = await screen.findByTestId('gauntlet-dsr');
		expect(score.textContent).toContain(`${total} trials · ${breakdown}`);
		expect(score.title).toContain('Exact repeats count once');
		expect(score.title).toContain('correlated results');
	});

	it('counts execution profiles once beyond the default', async () => {
		api.status.mockResolvedValue({
			...report, deflated_sharpe: {
				dsr: 0.51, n_trials: 44, n_trials_base: 13, swarm_cluster_attempts: 1,
				preview_trials: 2, execution_profile_trials: 16
			}
		});
		card();
		const score = await screen.findByTestId('gauntlet-dsr');
		expect(score.textContent).toContain('44 trials · 13 opt × 2 swarm + 2 preview trials + 16 profiles');
		expect(score.title).toContain('reference profile is already included');
	});

	it('keeps the margin-weighted number neutral when the required set is incomplete', async () => {
		api.status.mockResolvedValue(report);
		card();
		const score = await screen.findByTestId('gauntlet-composite-score');
		expect(score.textContent).toContain('99.9');
		expect(score.textContent).toContain('Weighted score');
		expect(score.textContent).not.toMatch(/floor|minimum/i);
		expect(score.className).not.toMatch(/emerald|red-|yellow-/);
		expect(screen.queryByTestId('gauntlet-ready-for-paper')).toBeNull();
		expect(api.approvals).not.toHaveBeenCalled();
	});

	it('names only the queued paper request, even on a contradictory legacy ready flag', async () => {
		api.status.mockResolvedValue({ ...report, ready_for_paper: true, pending_paper_approval_id: 27 });
		card();
		const banner = await screen.findByTestId('gauntlet-approval-pending');
		expect(banner.textContent).toContain('#27');
		expect(banner.querySelector('a')?.getAttribute('href')).toBe('/agents?decision=27#decisions');
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
		expect(api.approvals).not.toHaveBeenCalled();
	});

	it('checks the actual pending queue while an older backend lacks the new ID', async () => {
		api.status.mockResolvedValue({ ...report, ready_for_paper: true, pending_paper_approval_id: undefined });
		api.approvals.mockResolvedValue([
			{ id: 23, target_id: 'S1', requested_status: 'live_graduated' },
			{ id: 22, target_id: 'S2', requested_status: 'paper' },
			{ id: 21, target_id: 'S1', requested_status: 'paper' },
		]);
		card();
		expect((await screen.findByTestId('gauntlet-approval-pending')).textContent).toContain('#21');
		expect(api.approvals).toHaveBeenCalledWith(expect.objectContaining({
			status: 'pending_approval', approval_type: 'strategy_promotion_approval', target_type: 'strategy', target_id: 'S1',
		}));
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
	});

	it('offers a refresh instead of a duplicate promotion if legacy approval lookup fails', async () => {
		api.status.mockResolvedValue({ ...report, ready_for_paper: true, pending_paper_approval_id: undefined });
		api.approvals.mockRejectedValueOnce(new Error('offline'));
		card();
		await screen.findByText(/could not check paper approvals/i);
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
		screen.getByRole('button', { name: 'Refresh' }).click();
		await screen.findByTestId('gauntlet-ready-for-paper');
	});

	it('ignores late response and approval details from a previously opened strategy', async () => {
		let resolveOld!: (payload: unknown) => void;
		api.status.mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve; }));
		api.status.mockResolvedValueOnce({ ...report, strategy_id: 'S2', pending_paper_approval_id: 29 });
		const view = card();
		await waitFor(() => expect(api.status).toHaveBeenCalledWith('S1'));
		await view.rerender({ strategyId: 'S2' });
		await screen.findByTestId('gauntlet-composite-score');
		resolveOld({ ...report, ready_for_paper: true, pending_paper_approval_id: 31 });
		await tick();
		await tick();
		expect(screen.getByTestId('gauntlet-approval-pending').textContent).toContain('#29');
		expect(screen.queryByRole('button', { name: 'Promote' })).toBeNull();
	});

	it('does not count an old-engine verdict or a historical step without its result as a pass', async () => {
		api.status.mockResolvedValue({
			...report,
			tests: {
				walk_forward: { status: 'passed', verdict: 'PASS', stale: true, stale_engine: true },
				parameter_jitter: { status: 'passed', verdict: null, error: 'Missing result' },
			},
		});
		card();
		const cardNode = await screen.findByTestId('gauntlet-composite-score');
		expect(cardNode.parentElement?.textContent).toContain('0 / 5 passed');
		expect(screen.getByTestId('gauntlet-stale-warning').textContent).toMatch(/engine/i);
		expect(screen.getByTestId('gauntlet-test-verdict-parameter_jitter').textContent).not.toContain('PASS');
		expect(screen.getByTestId('gauntlet-test-verdict-walk_forward').className).not.toContain('emerald');
	});

	it('distinguishes a paper review based on fold rate from a full walk-forward pass', async () => {
		api.status.mockResolvedValue({
			...report,
			tests: {
				walk_forward: {
					status: 'passed', verdict: 'PASS', rescued_by_fold_pass_rate: true, verdict_raw: 'FAIL', fold_pass_rate: 0.75,
				},
			},
		});
		card();
		const warning = await screen.findByTestId('gauntlet-paper-only');
		expect(warning.textContent).toContain('Walk-Forward returned FAIL');
		expect(warning.textContent).toContain('75% of periods had positive out-of-sample Sharpe');
		expect(warning.textContent).toContain('Probation still requires a full walk-forward pass');
		expect(screen.getByTestId('gauntlet-test-verdict-walk_forward').textContent).toContain('PASS*');
		expect(screen.getByLabelText('Walk-Forward paper review only').className).not.toContain('emerald');
	});

	it('polls a first running payload until the backend returns a current verdict', async () => {
		api.status.mockResolvedValueOnce({ ...report, tests: { walk_forward: { status: 'running', verdict: null } } });
		api.status.mockResolvedValueOnce({ ...report, tests: { walk_forward: { status: 'passed', verdict: 'PASS' } } });
		render(GauntletStatusCard, { props: { strategyId: 'S1', stage: 'gauntlet', pollIntervalMs: 15 } });
		await waitFor(() => expect(screen.getByTestId('gauntlet-test-verdict-walk_forward').textContent).toContain('PASS'));
		expect(api.status).toHaveBeenCalledTimes(2);
	});

	it('retains the fractional ranking in Forge without comparing it to the gate', () => {
		const entry: PipelineExplainStrategy = {
			id: 'S1', display_id: 'S1', name: 'Signal', symbol: 'BTC/USDT', timeframe: '1h', type: 'ema_cross',
			stage: 'gauntlet', stage_label: 'Gauntlet', stage_changed_at: null, days_in_stage: null, demotion_count: 0,
			status: 'waiting_evidence', promotable: false, gate_reason: null, blockers: [], readiness_steps: [],
			gauntlet: { ...report, current_step: null, workflow_status: 'blocked_runtime' },
			next_action: null, next_transition: null, pending_approval: null, last_rejection: null, rejections_in_stage: 0,
			evidence: { validation_tests: {
				walk_forward: { status: 'passed', verdict: null, stale: false, stale_engine: false, age_days: null, at: null },
				cost_stress: { status: 'passed', verdict: 'PASS', stale: true, stale_engine: true, age_days: 3, at: null },
			} },
		};
		const row = parseManagerRow({ id: 'S1', name: 'Signal', stage: 'gauntlet', symbol: 'BTC/USDT', timeframe: '1h' });
		render(StrategyPeek, { props: { row, title: 'Signal', entry } });
		const peek = screen.getByTestId('forge-peek');
		expect(peek.textContent).toContain('Weighted score');
		expect(peek.textContent).toContain('99.9 / 100');
		expect(peek.textContent).not.toContain('/ min 60');
		expect(peek.textContent).toContain('No verdict');
		expect(peek.textContent).toContain('Stale engine');
		expect(peek.textContent).not.toContain('PASS');
	});
});
