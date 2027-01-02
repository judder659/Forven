import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError, DEFAULT_TIMEOUT_MS, LONG_TIMEOUT_MS } from '$lib/api/core';
import type { ResearchDecision, ResearchReport } from '$lib/api/researchPolicy';
import ResearchCoordination from '$lib/components/agents/missions/ResearchCoordination.svelte';
import DecisionsPanel from '$lib/components/approvals/DecisionsPanel.svelte';

const api = vi.hoisted(() => ({ request: vi.fn(), missions: vi.fn(), approvals: vi.fn(), approve: vi.fn() }));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: api.request,
}));
vi.mock('$lib/api/researchMissions', async original => ({
	...await original<typeof import('$lib/api/researchMissions')>(), listResearchMissions: api.missions,
}));
vi.mock('$lib/api/forven', async original => ({
	...await original<typeof import('$lib/api/forven')>(), getApprovals: api.approvals, approveApproval: api.approve,
}));
vi.mock('$lib/utils/realtime', () => ({ createRealtimeRefresh: () => ({ start: vi.fn(), stop: vi.fn() }) }));

const path = '/research/policy';
const stamp = '2026-12-30T00:00:00Z';
const expiry = '2027-01-14T00:00:00Z';
const worker = {
	agent_id: 'simulation-agent', identity: 'b'.repeat(32), enabled: true, bindable: false, bound: true,
	eligible: true, reason: null, preference: 100, binding_version: 0, configuration_digest: '1'.repeat(64),
};
const pending: ResearchDecision = {
	id: 'f'.repeat(32), scope: 'synthetic', source_id: 'a'.repeat(64), source_version: 1, source_at: stamp,
	evidence_digest: 'e'.repeat(64), mode: 'assisted', policy_version: 3, created_at: stamp, expires_at: expiry,
	brain_id: 11, version: 1, state: 'pending', reason: 'Review evidence.', changed_at: stamp,
	mission_id: null, task_display_id: null, actionable: true, declinable: true, outcome: null,
	plan: { title: 'Test claim', question: 'Does the filter help?', control: 'No filter.', reason: 'Compare outcomes.',
		alternative: 'Leave unchanged.', stop: 'After one comparison.', worker, max_tokens: 16, max_microusd: 0 },
};
const report: ResearchReport = {
	policy: {
		version: 3, mode: 'assisted', effective_mode: 'assisted', starts_at: stamp, revoked_at: null, reason: null,
		system_mode: 'auto', system_hold: null, used_experiments: 0, active_experiments: 0,
		legacy: { owner: 'legacy', enabled: false },
		grant: {
			scopes: ['synthetic'], expires_at: expiry, max_experiments: 1, concurrency: 1, daily_tokens: 16,
			weekly_tokens: 16, daily_microusd: 0, weekly_microusd: 0, planning_daily_microusd: 0,
			allowed_models: [], destinations: ['local'],
		},
	},
	comparison: { operation: 'comparison', version: 1, selected: worker.agent_id, reason: null, candidates: [worker] },
	research: { operation: 'research', version: 1, selected: null, reason: 'Unassigned',
		candidates: [{ ...worker, agent_id: 'custom', bound: false, eligible: false, bindable: true }] },
	route: { status: 'hold', reason: 'No planner available.', destination: null, access: 'unverified', route_id: null, fallback_count: 0 },
	planning: { settled_microusd: 0, reserved_microusd: 0, reserved_tokens: 0, settled_tokens: 0, unresolved: 0, attempts: 0, fallbacks: 0, overruns: 0 },
	week: { since: stamp, decisions: 1, started: 0, completed: 0, held: 0, verified: 0,
		settled_microusd: 0, reserved_microusd: 0, unresolved: 0, tokens: 0,
		forward: { persisted: 1, not_repeated: 2, unresolved: 3, unverified: 1, truncated: true } },
	items: [pending], next_cursor: null,
};
const button = (name: string) => screen.getByRole('button', { name });
const click = (name: string) => fireEvent.click(button(name));
const open = async (onDenied = vi.fn()) => {
	render(ResearchCoordination, { onDenied });
	expect(api.request).not.toHaveBeenCalled();
	await click('Research coordination');
	await screen.findByText('Test claim');
};
const body = (i = 1) => JSON.parse(api.request.mock.calls[i][1].body);
const overviewCall = [path, { timeoutMs: LONG_TIMEOUT_MS }];
const detailCall = [path + '/decisions/' + pending.id, { timeoutMs: LONG_TIMEOUT_MS }];
const post = (id: string, timeoutMs = DEFAULT_TIMEOUT_MS) => [id, expect.objectContaining({ method: 'POST', timeoutMs })];
beforeEach(() => {
	api.request.mockReset().mockResolvedValue(report);
	api.approvals.mockReset().mockResolvedValue([]);
	api.missions.mockReset().mockResolvedValue({ enabled: true, capability: { coordination_policy: true } });
	api.approve.mockReset();
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

describe('Research coordination', () => {
	it('shows the runtime configuration without implying a successful check', async () => {
		api.request.mockResolvedValue({ ...report, policy: { ...report.policy, coordinator: 'runtime' } });
		await open();
		expect(screen.getByText(/Scheduled checks use the paper runtime/)).toBeVisible();
		expect(screen.getByText(/No scheduled attempt recorded/)).toBeVisible();
		expect(screen.queryByText(/offline runner starts separately/)).toBeNull();
	});

	it('offers Stop from the lightweight status while the first report is still loading', async () => {
		let finish!: (value: ResearchReport) => void;
		const stopped = { ...report.policy, mode: 'stopped', effective_mode: 'stopped', version: 4, grant: null };
		api.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce(report.policy).mockResolvedValueOnce(stopped)
			.mockResolvedValueOnce({ ...report, policy: stopped, items: [] });
		render(ResearchCoordination, { onDenied: vi.fn() });
		await click('Research coordination');
		expect(await screen.findByRole('button', { name: 'Stop research' })).toBeEnabled();
		expect(screen.queryByRole('button', { name: 'Check for work' })).toBeNull();
		await click('Stop research');
		await screen.findByText(/Saved Stopped research/);
		finish(report);
		await waitFor(() => expect(screen.getByText('Stopped research · v4')).toBeVisible());
		expect(api.request.mock.calls).toEqual([overviewCall, [path + '/status'], post(path), overviewCall]);
	});

	it.each([
		['Check for work', 'Confirm check', path + '/check'],
		['Accept research', 'Confirm acceptance', path + '/decisions/' + pending.id],
		['Decline research', 'Confirm decline', path + '/decisions/' + pending.id],
	])('keeps Stop in reach during %s and ignores the superseded response', async (start, confirm, endpoint) => {
		await open();
		let finishWork!: () => void;
		let finishStop!: () => void;
		const stopped = { ...report.policy, mode: 'stopped', effective_mode: 'stopped', version: 4, grant: null };
		api.request.mockReturnValueOnce(new Promise(resolve => {
			finishWork = () => resolve({ ...pending, state: 'dispatched', reason: 'Late response' });
		})).mockReturnValueOnce(new Promise(resolve => { finishStop = () => resolve(stopped); }))
			.mockResolvedValueOnce({ ...report, policy: stopped, items: [] });
		await click(start);
		await click(confirm);
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(button(start)).toBeDisabled();
		expect(button('Stop research')).toBeEnabled();
		await click('Stop research');
		if (start === 'Accept research') finishWork();
		await screen.findByText('Stopping research…');
		expect(button('Stop research')).toBeDisabled();
		await click('Stop research');
		finishStop();
		await screen.findByText(/Saved Stopped research/);
		if (start !== 'Accept research') finishWork();
		await waitFor(() => expect(screen.getByText('Stopped research · v4')).toBeVisible());
		expect(screen.queryByText(/Late response/)).toBeNull();
		expect(api.request.mock.calls).toEqual([overviewCall, post(endpoint, LONG_TIMEOUT_MS), post(path), overviewCall]);
	});

	it('stops during an ordinary refresh and ignores a late response from the previous grant', async () => {
		await open();
		let finish!: (value: ResearchReport) => void;
		const stopped = { ...report.policy, mode: 'stopped', effective_mode: 'stopped', version: 4, grant: null };
		api.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce(stopped).mockResolvedValueOnce({ ...report, policy: stopped, items: [] });
		await click('Refresh research');
		expect(button('Accept research')).toBeDisabled();
		expect(button('Stop research')).toBeEnabled();
		await click('Stop research');
		await screen.findByText(/Saved Stopped research/);
		expect(api.request.mock.calls).toEqual([overviewCall, overviewCall, post(path), overviewCall]);
		expect(body(2)).toEqual({ mode: 'stopped', expected_version: 3, grant: null });
		finish(report);
		await waitFor(() => expect(button('Refresh research')).toBeEnabled());
		expect(screen.getByText('Stopped research · v4')).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Stop research' })).toBeNull();
		expect(screen.queryByText('Test claim')).toBeNull();
	});

	it('rechecks expanded history and discards old details when the same decision refreshes twice', async () => {
		const item = { ...pending, scope: 'queue_replay', state: 'completed', mission_id: 'm1',
			actionable: false, declinable: false, outcome: 'contradicted' };
		const overview = { ...report, items: [item] };
		const detail = (current: number | null, reason?: string) => ({ ...item, history: [], usage: null, assignment: null,
			setting_diff: { setting: 'max_in_flight', baseline: 2, variant: 4, current, reason, stale: !!reason || current !== 2,
				uncertainty: 'Simulated.', rollback: 'Review previous settings.' } });
		let finish!: (value: ReturnType<typeof detail>) => void;
		api.request.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail(2))
			.mockResolvedValueOnce(overview).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail(3))
			.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail(2, 'Daily creation budget changed.'))
			.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail(null));
		await open();
		await click('Decision history');
		await screen.findByText(/Current value · 2/);
		await click('Refresh research');
		await screen.findByText('Reading…');
		expect(screen.queryByText(/Current value/)).toBeNull();
		await click('Refresh research');
		expect(await screen.findByText(/Current value · 3/)).toBeVisible();
		finish(detail(2));
		await waitFor(() => expect(button('Hide history')).toBeEnabled());
		expect(screen.queryByText(/Current value · 2/)).toBeNull();
		expect(screen.getByText(/Do not apply this result/)).toBeVisible();
		await click('Refresh research');
		expect(await screen.findByText(/Daily creation budget changed/)).toHaveTextContent('Do not apply this result');
		expect(screen.getByText(/Current value · 2/)).toBeVisible();
		await click('Refresh research');
		expect(await screen.findByText(/Current value · Unavailable/)).toBeVisible();
		expect(screen.getByText(/Do not apply this result/)).toBeVisible();
		expect(api.request.mock.calls).toEqual(Array(5).fill([overviewCall, detailCall]).flat());
	});

	it('reports a saved scan and failed selection without retrying or exposing diagnostics', async () => {
		await open();
		api.request.mockRejectedValueOnce(new ApiError(408, 'private diagnostic', {
			detail: { current: { paper_scan_saved: true, selection_completed: false } },
		}));
		await click('Check for work');
		await click('Confirm check');
		expect(await screen.findByText(/The paper scan was saved/)).toHaveTextContent('Selection did not finish');
		expect(screen.queryByText(/private diagnostic/)).toBeNull();
		expect(api.request.mock.calls).toEqual([overviewCall, post(path + '/check', LONG_TIMEOUT_MS), overviewCall]);
	});

	it('offers only decline when a pending decision remains valid but the worker is unavailable', async () => {
		const item = { ...pending, actionable: false, reason: 'No eligible worker or shared slot.' };
		api.request.mockResolvedValueOnce({ ...report, items: [item] })
			.mockResolvedValueOnce({ ...item, state: 'rejected', declinable: false })
			.mockResolvedValueOnce({ ...report, items: [] });
		await open();
		expect(screen.queryByRole('button', { name: 'Accept research' })).toBeNull();
		await click('Decline research');
		await click('Confirm decline');
		await screen.findByText(/Declined · Rejected/);
		expect(body()).toEqual({ action: 'reject', policy_version: 3, expected_version: 1, evidence_digest: pending.evidence_digest });
	});

	it('blocks both options after evidence changes until a new overview confirms the choices', async () => {
		await open();
		api.request.mockResolvedValueOnce({ ...pending, evidence_digest: 'c'.repeat(64), history: [] });
		await click('Decision history');
		await screen.findByText(/The decision changed/);
		await click('Hide history');
		expect(button('Accept research')).toBeDisabled();
		expect(button('Decline research')).toBeDisabled();
		await click('Refresh research');
		await waitFor(() => expect(button('Accept research')).toBeEnabled());
		expect(button('Decline research')).toBeEnabled();
		expect(screen.queryByText(/The decision changed/)).toBeNull();
	});

	it('explains carryover from admission independently of settled costs and pending calls', async () => {
		api.request.mockResolvedValueOnce({ ...report, allowance: { hold: null, remaining: {
			daily_tokens: 0, weekly_tokens: 0, daily_microusd: 0, weekly_microusd: 0,
		}, committed: { daily_tokens: 16, weekly_tokens: 16,
			daily_reset_at: '2026-12-31T00:00:00Z', weekly_reset_at: '2027-01-04T00:00:00Z' } } });
		await open();
		const text = screen.getByText(/Mission ceilings committed across grants/);
		expect(text).toHaveTextContent('Today 16 tokens (reset 2026-12-31 00:00:00 UTC)');
		expect(text).toHaveTextContent('This week 16 tokens (reset 2027-01-04 00:00:00 UTC)');
		expect(text).toHaveTextContent('Each admission counts even if stopped before a call');
		expect(screen.getByText(/Settled · \$0.00/)).toHaveTextContent('Tokens · 0 · Reserved $0.00');
	});

	it('distinguishes remaining grant amounts from unresolved receipts', async () => {
		api.request.mockResolvedValueOnce({ ...report, allowance: { remaining: {
			daily_tokens: 3, weekly_tokens: 8, daily_microusd: 0, weekly_microusd: 0,
		}, hold: null } }).mockResolvedValueOnce({ ...report, allowance: { remaining: null, hold: 'Reconcile receipts.' } });
		await open();
		expect(screen.getByText(/Remaining after reservations/)).toHaveTextContent('Today 3 tokens and $0.00. This week 8 tokens');
		await click('Refresh research');
		expect(await screen.findByText(/Remaining allowance unavailable/)).toHaveTextContent('Reconcile receipts.');
		expect(screen.queryByText(/Remaining after reservations/)).toBeNull();
	});

	it('traces worker contributions to the original decision and reports limited coverage', async () => {
		const comparison = {
			...worker, operation: 'comparison', scope: 'synthetic', version: 2, route: null, model: null,
			assignments: 2, completed: 1, held: 0, stopped: 1, pending: 0, attempts: 2, failed_attempts: 1,
			verified: 0, negative: 0, inconclusive: 0, unverified: 1, calls: 0, unresolved: 1, settled_microusd: null,
			sources: [{ decision_id: pending.id, brain_id: 11 }, { decision_id: 'a'.repeat(32), brain_id: 12 }],
		};
		api.request.mockResolvedValueOnce({ ...report, week: { ...report.week, started: 4, decisions: 4,
			contributions: { covered: 2, unattributed: 1, truncated: true, items: [comparison] },
		} });
		await open();
		await fireEvent.click(screen.getByText(/Worker contributions · 2 of 4 starts attributed/));
		expect(screen.getByText(/Partial coverage/)).toHaveTextContent('Only recent starts were checked');
		expect(screen.getByText(/Assignments completed · 1 of 2/)).toBeVisible();
		expect(screen.getByText(/Task attempts · 2 total · 1 failed/)).toHaveTextContent('operational interruptions such as timeouts');
		expect(screen.getByText(/No verified route/)).toHaveTextContent('Assignments with unresolved usage 1');
		expect(screen.getByText(/Worker spend · Unavailable/)).toHaveTextContent('Per verified comparison · Unavailable');
		await fireEvent.click(screen.getByText(/Assignment v2 · Binding v0/));
		expect(screen.getByText('Identity ' + worker.identity)).toBeVisible();
		expect(screen.getByRole('link', { name: 'Open Brain record #12' })).toHaveAttribute('href', '/brain?tab=decisions&d_id=12');
		expect(api.request.mock.calls).toEqual([overviewCall]);
	});

	it('loads read-only cost coverage and contribution, never treats a zero denominator as a verified result', async () => {
		await open();
		expect(screen.getByText(/Cost per verified comparison · Unavailable/)).toBeVisible();
		expect(screen.getByText(/1 repeated · 2 did not repeat/)).toHaveTextContent('Partial results');
		api.request.mockResolvedValueOnce({ ...pending, history: [{ version: 1, created_at: stamp, state: 'pending', reason: 'Proposed' }],
			usage: null, assignment: null });
		await click('Decision history');
		expect(await screen.findByText(/v1 · Pending · Proposed/)).toBeVisible();
		expect(screen.getByRole('link', { name: 'Brain decision #11' })).toHaveAttribute('href', '/brain?tab=decisions&d_id=11');
		expect(api.request.mock.calls).toEqual([overviewCall, detailCall]);
	});

	it('requires explicit review, binds acceptance to the displayed version and prevents a double submit', async () => {
		await open();
		await click('Accept research');
		expect(screen.getByRole('dialog')).toHaveTextContent('$0.00 · 16 tokens');
		let finish!: (result: ResearchDecision) => void;
		const held: ResearchDecision = { ...pending, version: 3, state: 'held', actionable: false, reason: 'All slots used.' };
		api.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; })).mockResolvedValueOnce({ ...report, items: [held] });
		const confirm = button('Confirm acceptance');
		await fireEvent.click(confirm);
		await fireEvent.click(confirm);
		expect(api.request.mock.calls).toEqual([overviewCall, post(path + '/decisions/' + pending.id, LONG_TIMEOUT_MS)]);
		expect(body()).toEqual({ action: 'accept', policy_version: 3, expected_version: 1, evidence_digest: pending.evidence_digest });
		finish(held);
		await screen.findByText(/Accepted, then held/);
		expect(screen.queryByRole('button', { name: 'Accept research' })).toBeNull();
	});

	it('rereads after a conflict and a lost response without repeating the action', async () => {
		await open();
		api.request.mockRejectedValueOnce(new ApiError(409, 'private error'))
			.mockResolvedValueOnce({ ...report, items: [{ ...pending, actionable: false, declinable: false }] });
		await click('Decline research');
		await click('Confirm decline');
		await screen.findByText(/request was declined/);
		expect(body().action).toBe('reject');
		expect(screen.queryByRole('button', { name: 'Decline research' })).toBeNull();
		api.request.mockRejectedValueOnce(new ApiOutcomeUnknownError('POST', path + '/check'));
		await click('Check for work');
		await click('Confirm check');
		await screen.findByText(/Result unconfirmed/);
		expect(api.request.mock.calls).toEqual([overviewCall, post(path + '/decisions/' + pending.id, LONG_TIMEOUT_MS), overviewCall, post(path + '/check', LONG_TIMEOUT_MS), overviewCall]);
		expect(body(3)).toEqual({ expected_version: 3 });
	});

	it('grants only selected offline work and stops immediately without affecting other schedules', async () => {
		await open();
		await click('Edit research policy');
		await fireEvent.change(screen.getByLabelText('Research mode'), { target: { value: 'autonomous' } });
		await click('Review grant');
		expect(screen.getByRole('dialog')).toHaveTextContent('Automatically within this grant');
		expect(api.request).toHaveBeenCalledTimes(1);
		api.request.mockResolvedValueOnce({ mode: 'autonomous', version: 4 })
			.mockResolvedValueOnce({ ...report, policy: { ...report.policy, version: 4, mode: 'autonomous', effective_mode: 'autonomous' } });
		await click('Confirm grant');
		await screen.findByText(/Saved Autonomous research/);
		expect(body()).toEqual({ expected_version: 3, mode: 'autonomous', grant: { ...report.policy.grant, expires_at: expect.any(String) } });
		expect(screen.queryByRole('button', { name: 'Accept research' })).toBeNull();
		api.request.mockResolvedValueOnce({ mode: 'stopped', version: 5 });
		await click('Stop research');
		await screen.findByText(/Saved Stopped research/);
		expect(body(3)).toEqual({ mode: 'stopped', expected_version: 4, grant: null });
	});

	it('flags stale settings and leaves costs unavailable when receipts are missing', async () => {
		const setting = { ...pending, scope: 'queue_replay', actionable: false, receipt_hold: true,
			state: 'completed', mission_id: 'm1', outcome: 'stale' };
		api.request.mockResolvedValueOnce({ ...report, items: [setting], week: { ...report.week,
			verified: 1, completed: 2, unverified: 1, inconclusive: 0, unresolved: 1, receipt_holds: 1,
			tokens: null, settled_microusd: null, truncated: true,
		} });
		await open();
		expect(screen.getByText(/Settled · Unavailable/)).toHaveTextContent('Tokens · Unavailable');
		expect(screen.getByText(/Cost per verified comparison · Unavailable/)).toBeVisible();
		expect(screen.getByText(/Usage is unavailable/)).toBeVisible();
		api.request.mockResolvedValueOnce({ ...setting, history: [], usage: null, assignment: null,
			setting_diff: { setting: 'max_in_flight', baseline: 2, variant: 4, current: 3, stale: true,
				uncertainty: 'Simulated.', rollback: 'Review previous settings.' } });
		await click('Decision history');
		expect(await screen.findByText(/Do not apply this result/)).toBeVisible();
		expect(screen.getByText(/Mission usage · Unavailable/)).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Accept research' })).toBeNull();
	});

	it('preserves an immediate stop when weekly evidence is unavailable', async () => {
		api.request.mockRejectedValueOnce(new ApiError(503, 'private diagnostic')).mockResolvedValueOnce(report.policy);
		render(ResearchCoordination, { onDenied: vi.fn() });
		await click('Research coordination');
		await screen.findByText(/Only the current policy could be verified/);
		expect(screen.queryByText(/private diagnostic|Test claim/)).toBeNull();
		expect(screen.queryByRole('button', { name: 'Check for work' })).toBeNull();
		api.request.mockResolvedValueOnce({ mode: 'stopped', version: 4 })
			.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
			.mockResolvedValueOnce({ ...report.policy, mode: 'stopped', effective_mode: 'stopped', grant: null, version: 4 });
		await click('Stop research');
		await screen.findByText(/Saved Stopped research/);
		expect(api.request.mock.calls).toEqual([overviewCall, [path + '/status'], post(path), overviewCall, [path + '/status']]);
		expect(body(2)).toEqual({ mode: 'stopped', expected_version: 3, grant: null });
		expect(screen.queryByRole('button', { name: 'Stop research' })).toBeNull();
	});

	it('allows a worker binding only for a matching immutable identity', async () => {
		await open();
		await fireEvent.click(screen.getByText('Worker eligibility and planning costs'));
		await fireEvent.click(screen.getByText(/Research · Unassigned/));
		await fireEvent.click(screen.getByLabelText('Allow custom'));
		await click('Review assignment');
		await click('Confirm assignment');
		await screen.findByText(/Updated the local evidence assignment/);
		expect(api.request.mock.calls[1]).toEqual(post(path + '/workers/custom'));
		expect(body()).toEqual({ identity: worker.identity, expected_version: 0, enabled: true, preference: 100 });
	});

	it('discards the old review after losing access', async () => {
		const denied = vi.fn();
		await open(denied);
		await click('Accept research');
		api.request.mockRejectedValueOnce(new ApiError(403, 'private error'));
		await fireEvent(window, new Event('focus'));
		await waitFor(() => expect(denied).toHaveBeenCalled());
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.queryByText(/Test claim|private error/)).toBeNull();
	});

	it('keeps the research decision separate from generic approval handlers behind an explicit capability', async () => {
		const view = render(DecisionsPanel, { showEmpty: true, researchLink: false });
		await screen.findByText(/No pending decisions/);
		expect(api.missions).not.toHaveBeenCalled();
		await view.rerender({ showEmpty: true, researchLink: true });
		await screen.findByText('Test claim');
		expect(api.missions).toHaveBeenCalledWith(undefined, null, 1);
		api.request.mockResolvedValueOnce({ ...pending, state: 'rejected' });
		await click('Decline research');
		await click('Confirm decline');
		await screen.findByText(/Declined · Rejected/);
		expect(api.approve).not.toHaveBeenCalled();
		await view.rerender({ showEmpty: true, researchLink: false });
		expect(screen.queryByText('Test claim')).toBeNull();
	});
});

describe('Local follow-up studies', () => {
	it.each([
		['Local BTC study after confirmed overlap', /btc overlap/i],
		['Local BTC study after a confirmed range gap', /btc range gap/i],
	] as const)('requires explicit paper authority and sufficient allowance for %s', async (name, expected) => {
		await open();
		await click('Edit research policy');
		const study = screen.getByLabelText(name);
		expect(study).not.toBeChecked();
		await fireEvent.click(study);
		await click('Review grant');
		expect(screen.getByRole('alert')).toHaveTextContent('Select paper follow-up');
		expect(api.request).toHaveBeenCalledTimes(1);
		await fireEvent.click(screen.getByLabelText('Paper gap follow-up'));
		await fireEvent.input(screen.getByLabelText('Experiment limit'), { target: { value: '3' } });
		await click('Review grant');
		expect(screen.getByRole('dialog')).toHaveTextContent(expected);
		expect(screen.getByRole('dialog')).toHaveTextContent('Local only');
	});

	it('shows the tested exclusions without offering a retirement action', async () => {
		api.request.mockResolvedValueOnce({ ...report, items: [{ ...pending, scope: 'paper_gap', state: 'completed',
			actionable: false, declinable: false, outcome: 'persisted', alternatives: {
				conclusion: 'Keep the book unchanged.', assumptions: 'Cash held fixed.', limit: 'Three weeks.',
				windows: [{ end: stamp }], options: [{ remove: ['S1', 'S2'], deltas: [-0.01, 0, 0.02],
					minimum_without_one_day: -0.02, drawdown_change_max: 0.01, lost_coverage: ['BTC/volatile'], review: false }],
			},
		}] });
		await open();
		await fireEvent.click(screen.getByText('Keep the book unchanged.'));
		expect(screen.getByText(/Without S1 and S2/)).toHaveTextContent('-1.00 / 0.00 / 2.00');
		expect(screen.getByText(/Lowest change/)).toHaveTextContent('BTC/volatile');
		expect(api.request).toHaveBeenCalledTimes(1);
		expect(screen.queryByRole('button', { name: /retire|remove/i })).toBeNull();
	});
});

describe('Research candidate review', () => {
	const item = { ...pending, scope: 'btc_overlap', state: 'completed', mission_id: 'm1',
		actionable: false, declinable: false, outcome: 'supported_in_scope', receipt_hold: false };
	const overview = { ...report, items: [item] };
	const candidate = {
		title: 'Selective pullback', mechanism: 'Wait for extra volume.', control: 'The same entry without a filter.',
		disproof: 'The advantage disappears after costs.', cutoff: stamp, digest: '9'.repeat(64),
		proposed_trades: 31, control_trades: 46, gain_pp: 1.75, stressed_gain_pp: 0.25,
		experiment_id: 'exp', parent_mission_id: 'parent', evidence_ids: ['one', 'two'],
		can_submit: true, task_id: null, hold: null,
	};
	const detail = { ...item, history: [], usage: null, assignment: null, candidate };

	it('shows the later comparison and source while the independent review is held', async () => {
		api.request.mockResolvedValueOnce(overview).mockResolvedValueOnce({ ...detail, candidate: {
			...candidate, can_submit: false, hold: 'Independent review required.',
		} });
		await open();
		await click('Decision history');
		const section = await screen.findByRole('region', { name: 'Research candidate' });
		expect(section).toHaveTextContent('31 proposed · 46 control');
		expect(section).toHaveTextContent('0.25 pp');
		expect(section).toHaveTextContent('Independent review required.');
		expect(screen.getByRole('link', { name: 'Original paper investigation' })).toHaveAttribute('href', '/agents?tab=missions&missionId=parent');
		expect(screen.queryByRole('button', { name: 'Review developer task' })).toBeNull();
		expect(api.request.mock.calls).toEqual([overviewCall, detailCall]);
	});

	it('requires a separate confirmation with the displayed digest, then shows the saved developer task', async () => {
		api.request.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail)
			.mockResolvedValueOnce({ task_id: 63, disposition: 'created' }).mockResolvedValueOnce(overview)
			.mockResolvedValueOnce({ ...detail, candidate: { ...candidate, can_submit: false, task_id: 63 } });
		await open();
		await click('Decision history');
		await screen.findByText('Selective pullback');
		await click('Review developer task');
		expect(screen.getByRole('dialog')).toHaveTextContent('normal developer budget');
		expect(screen.getByRole('dialog')).toHaveTextContent(candidate.digest);
		expect(api.request).toHaveBeenCalledTimes(2);
		await click('Queue developer task');
		expect(await screen.findByText(/Queued developer task #63/)).toBeVisible();
		expect(api.request.mock.calls[2][0]).toBe(path + '/decisions/' + item.id + '/candidate');
		expect(body(2)).toEqual({ digest: candidate.digest, confirm: 'SUBMIT_IDEA' });
		await click('Decision history');
		expect(await screen.findByRole('link', { name: 'Developer task #63' })).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Review developer task' })).toBeNull();
		expect(api.request).toHaveBeenCalledTimes(5);
	});

	it('discards the submission when the report is corrected during confirmation', async () => {
		const changed = { ...item, outcome: 'unverified' };
		api.request.mockResolvedValueOnce(overview).mockResolvedValueOnce(detail)
			.mockResolvedValueOnce({ ...report, items: [changed] }).mockResolvedValueOnce({ ...detail, ...changed });
		await open();
		await click('Decision history');
		await screen.findByText('Selective pullback');
		await click('Review developer task');
		await fireEvent(window, new Event('focus'));
		await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
		await waitFor(() => expect(api.request).toHaveBeenCalledTimes(4));
		expect(screen.queryByText('Selective pullback')).toBeNull();
		expect(api.request.mock.calls.every(([, options]) => !options?.method)).toBe(true);
	});
});
