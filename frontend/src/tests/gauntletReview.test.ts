import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PipelineExplainStrategy } from '$lib/api/lifecycle';
import StrategyPeek from '$lib/components/forge/StrategyPeek.svelte';
import GauntletStatusCard from '$lib/components/robustness/GauntletStatusCard.svelte';
import { parseManagerRow } from '$lib/utils/strategy';

const api = vi.hoisted(() => ({ status: vi.fn(), approvals: vi.fn() }));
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
		api.approvals.mockReset().mockResolvedValue([]);
	});
	afterEach(cleanup);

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
