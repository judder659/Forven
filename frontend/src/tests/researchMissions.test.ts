import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
import type { MissionCommand, MissionEvent, MissionPage, ResearchMission } from '$lib/api/researchMissions';
import MissionsView from '$lib/components/agents/missions/MissionsView.svelte';
import SettingsResult from '$lib/components/agents/missions/SettingsResult.svelte';

const api = vi.hoisted(() => ({
	goto: vi.fn(), get: vi.fn(), list: vi.fn(), events: vi.fn(), create: vi.fn(), command: vi.fn(), experiment: vi.fn(),
}));
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$lib/api/researchMissions', async original => ({
	...await original<typeof import('$lib/api/researchMissions')>(),
	getResearchMission: api.get, listResearchMissions: api.list, getMissionEvents: api.events,
	createResearchMission: api.create, commandResearchMission: api.command, getMissionExperiment: api.experiment,
}));

const market = 'BTC/USDT';
const timeframe = '4h';
const rule_digest = 'd'.repeat(64);
const claim = 'The volume filter improves net return in sideways markets.';
const control = 'Same pullback without the volume filter.';
const start = '2026-01-01T10:00:00+00:00';
function record(overrides: Partial<ResearchMission> = {}): ResearchMission {
	return {
		id: 'm1', objective: 'Does volume improve entry quality?', source: 'local',
		strategy_id: null, handoff: null, deadline_elapsed: false,
		market, timeframe, rule_digest, state: 'draft', version: 1, created_at: start, updated_at: start,
		summary: null, reason: null, stop_reason: null, next_action: 'Review the planned comparison.',
		limits: {
			max_experiments: 2, max_tokens: 100_000, max_cost_microusd: 10_000_000,
			deadline: new Date(Date.now() + 36_000_000).toISOString().slice(0, 19) + '.456789+00:00',
		},
		usage: { experiments: 0, tokens: 0, pending_tokens: 0, cost_microusd: 0, pending_microusd: 0 },
		pending_stops: 0, allowed_actions: ['start', 'edit', 'cancel'], experiments: [], attempts: [], reservations: [],
		...overrides,
	};
}

function history(overrides: Partial<MissionPage> = {}): MissionPage {
	return {
		items: [], next_cursor: null, enabled: true, disabled_reason: null,
		capability: {
			claim, control, market, timeframe, rule_digest, provider: 'local_fixture', fixture_tokens: 16,
			minimum_trades: 30, description: 'Sideways pullbacks only.', sources: ['synthetic', 'local'],
		},
		...overrides,
	};
}

function event(sequence: number, action: string): MissionEvent {
	return { sequence, actor: 'operator', action, from_state: null, to_state: 'draft', created_at: start, reason: null };
}

const button = (name: string) => screen.getByRole('button', { name });
const click = (name: string) => fireEvent.click(button(name));
const confirm = () => fireEvent.click(screen.getByTestId('desk-confirm-go'));
let current: ResearchMission;

beforeEach(() => {
	vi.resetAllMocks();
	vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
	current = record();
	api.list.mockResolvedValue(history());
	api.get.mockImplementation(async () => current);
	api.events.mockResolvedValue({ items: [], version: 1, next_cursor: null, has_more: false });
	api.goto.mockResolvedValue(undefined);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('mission drafts', () => {
	it('leaves the source unselected until chosen and retries only the identical draft after a lost response', async () => {
		api.create.mockRejectedValueOnce(new ApiOutcomeUnknownError('POST', '/research/missions')).mockResolvedValueOnce(current);
		const view = render(MissionsView, { missionId: null });
		await screen.findByText('Fill demo example');
		expect(screen.getByLabelText('Synthetic demo')).not.toBeChecked();
		expect(screen.getByLabelText('Local data')).not.toBeChecked();
		expect(screen.getByText(/16 simulated tokens/)).toBeInTheDocument();
		await click('Fill demo example');
		expect(screen.getByLabelText('Synthetic demo')).toBeChecked();
		await fireEvent.input(screen.getByLabelText('Model cost (USD)'), { target: { value: '0' } });
		await click('Save draft');
		await screen.findByText(/Receipt missing/);
		const body = api.create.mock.calls[0][0];
		expect(body).toMatchObject({
			submission_id: expect.any(String), market, timeframe, source: 'synthetic', rule_digest,
			limits: { max_experiments: 2, max_tokens: 100_000, max_cost_microusd: 0, deadline: expect.stringMatching(/Z$/) },
		});
		expect(button('Save draft')).toBeDisabled();
		await view.component.refresh();
		await vi.advanceTimersByTimeAsync(60_000);
		expect(api.create).toHaveBeenCalledTimes(1);
		expect(api.command).not.toHaveBeenCalled();
		await click('Retry same request');
		await waitFor(() => expect(api.goto).toHaveBeenCalledExactlyOnceWith('/agents?tab=missions&missionId=m1'));
		expect(api.create.mock.calls).toEqual([[body], [body]]);
		expect(view.component.hasChanges()).toBe(false);
	});

	it('uses the visible cursor and filters without picking a mission or starting work', async () => {
		api.list.mockResolvedValueOnce(history({ items: [current], next_cursor: 'more:2' }))
			.mockResolvedValueOnce(history({ items: [record({ id: 'older', objective: 'Older' })] }));
		render(MissionsView, { missionId: null });
		await screen.findByText(current.objective);
		await click('Next');
		expect(await screen.findByRole('link', { name: /Older/ })).toHaveAttribute('href', '/agents?tab=missions&missionId=older');
		expect(api.list).toHaveBeenCalledWith(undefined, 'more:2');
		await fireEvent.change(screen.getByLabelText('Filter missions by state'), { target: { value: 'paused' } });
		await screen.findByText('No missions in this state.');
		expect(api.list).toHaveBeenLastCalledWith('paused', null);
		expect(api.get).not.toHaveBeenCalled();
		expect(api.create).not.toHaveBeenCalled();
	});

	it.each(['synthetic', 'local'])('pins an optional registered candidate only for a local draft (%s)', async source => {
		api.create.mockResolvedValueOnce(current);
		render(MissionsView, { missionId: null });
		await screen.findByText('Fill demo example');
		await click('Fill demo example');
		const field = 'Registered strategy ID (optional)';
		expect(screen.queryByLabelText(field)).toBeNull();
		await fireEvent.click(screen.getByLabelText('Local data'));
		await fireEvent.input(screen.getByLabelText(field), { target: { value: 'S12' } });
		await click('Save draft');
		expect(api.create).not.toHaveBeenCalled();
		expect(screen.getByRole('alert')).toHaveTextContent('S00012');
		await fireEvent.input(screen.getByLabelText(field), { target: { value: 's00012' } });
		if (source === 'synthetic') await fireEvent.click(screen.getByLabelText('Synthetic demo'));
		await click('Save draft');
		const body = api.create.mock.calls[0][0];
		expect(body.source).toBe(source);
		if (source === 'local') expect(body.strategy_id).toBe('S00012');
		else expect(body).not.toHaveProperty('strategy_id');
		expect(api.command).not.toHaveBeenCalled();
	});

	it('requires a new draft after abandoning uncertain delivery', async () => {
		api.create.mockRejectedValueOnce(new TypeError('lost reply'));
		render(MissionsView, { missionId: null });
		await screen.findByText('Fill demo example');
		await click('Fill demo example');
		await click('Save draft');
		await screen.findByText(/Receipt missing/);
		await click('Stop retrying and review');
		expect(screen.queryByRole('button', { name: 'Save draft' })).toBeNull();
		await click('Start a new draft');
		expect(screen.getByLabelText('Research question')).toHaveValue('');
		expect(api.create).toHaveBeenCalledTimes(1);
	});

	it('edits the draft using an explicit review and preserves exact deadline precision and the selected source', async () => {
		api.command.mockResolvedValueOnce(current);
		render(MissionsView, { missionId: current.id });
		await screen.findByText('Edit draft');
		await click('Edit draft');
		await fireEvent.input(screen.getByLabelText('Research question'), { target: { value: 'Updated question' } });
		await click('Review changes');
		expect(api.command).not.toHaveBeenCalled();
		expect(screen.getByRole('dialog')).toHaveTextContent('Updated question');
		await confirm();
		expect(api.command).toHaveBeenCalledWith('m1', expect.objectContaining({
			action: 'edit', expected_version: 1, source: 'local', objective: 'Updated question', limits: current.limits,
		}));
	});
});

describe('bounded commands', () => {
	it('requires a separate review and reason for an independent validation handoff', async () => {
		current = record({
			strategy_id: 'S00012', state: 'awaiting_decision', version: 7, allowed_actions: ['handoff', 'close'],
		});
		api.command.mockImplementationOnce(async () => {
			current = { ...current, state: 'completed', version: 8, allowed_actions: [],
				handoff: { strategy_id: 'S00012', workflow_id: 'w42', report_id: 'report11', accepted_at: start, status: 'accepted' } };
			return current;
		});
		render(MissionsView, { missionId: current.id });
		await screen.findByText('Send for validation');
		await click('Send for validation');
		await fireEvent.input(screen.getByLabelText('Reason for this decision'), { target: { value: 'Check independently' } });
		await click('Review changes');
		expect(api.command).not.toHaveBeenCalled();
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('S00012');
		expect(dialog).toHaveTextContent('Validation may continue after the mission stops');
		await confirm();
		await screen.findByText('Accepted for validation');
		expect(api.command).toHaveBeenCalledExactlyOnceWith('m1', {
			action: 'handoff', expected_version: 7, command_id: expect.any(String), reason: 'Check independently',
		});
		const details = screen.getByRole('region', { name: 'Mission details' });
		expect(details).toHaveTextContent('Workflow · w42');
		expect(details).toHaveTextContent('Report · report11');
		expect(within(details).getByRole('link', { name: 'S00012' })).toHaveAttribute('href', '/lab/strategy/S00012');
		expect(details).not.toHaveTextContent(/passed|promoted/i);
		expect(screen.queryByRole('button', { name: 'Send for validation' })).toBeNull();
	});

	it('never offers synthetic data for validation or edits a saved candidate', async () => {
		current = record({ strategy_id: 'S00012', source: 'synthetic', allowed_actions: ['handoff'] });
		const view = render(MissionsView, { missionId: current.id });
		await screen.findByText(current.objective);
		expect(screen.queryByRole('button', { name: 'Send for validation' })).toBeNull();
		current = record({ strategy_id: 'S00012', version: 2 });
		await view.component.refresh();
		await click('Edit draft');
		expect(screen.queryByLabelText('Registered strategy ID (optional)')).toBeNull();
		expect(screen.getByLabelText('Synthetic demo')).toBeDisabled();
		expect(screen.getByLabelText('Local data')).toBeChecked();
		expect(api.command).not.toHaveBeenCalled();
	});

	it('revokes a pending resume review when the profile is disabled', async () => {
		current = record({ state: 'blocked', allowed_actions: ['resume', 'cancel'] });
		const view = render(MissionsView, { missionId: current.id });
		await screen.findByText('Resume', { selector: 'button' });
		await click('Resume');
		expect(screen.getByRole('dialog')).toHaveTextContent('Resume');
		api.list.mockResolvedValue(history({ enabled: false }));
		await view.component.refresh();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
		expect(button('Cancel mission')).toBeEnabled();
		expect(api.command).not.toHaveBeenCalled();
	});

	it('resumes blocked data collection only on fresh confirmation', async () => {
		current = record({ state: 'blocked', allowed_actions: ['resume', 'cancel'] });
		api.command.mockResolvedValueOnce(record({ state: 'active', version: 2, allowed_actions: ['pause'] }));
		render(MissionsView, { missionId: current.id });
		await screen.findByText('Resume', { selector: 'button' });
		await click('Resume');
		expect(api.command).not.toHaveBeenCalled();
		await confirm();
		expect(api.command).toHaveBeenCalledExactlyOnceWith('m1', {
			expected_version: 1, action: 'resume', command_id: expect.any(String),
		});
	});
	it('blocks double submit and requires fresh review after another tab changes the version', async () => {
		api.command.mockImplementationOnce(async () => {
			current = record({ version: 2, objective: 'Changed in another tab' });
			throw new ApiError(409, 'Conflict');
		}).mockResolvedValueOnce(current);
		render(MissionsView, { missionId: current.id });
		await screen.findByText('Start mission');
		await click('Start mission');
		const review = screen.getByRole('dialog');
		expect(review).toHaveTextContent(claim);
		expect(review).toHaveTextContent(control);
		expect(review).toHaveTextContent('$10.00');
		expect(review).toHaveTextContent('100,000');
		const submit = screen.getByTestId('desk-confirm-go');
		submit.click();
		submit.click();
		await screen.findByText('Changed in another tab');
		expect(screen.getByRole('alert')).toHaveTextContent('Review the latest version');
		expect(api.command).toHaveBeenCalledTimes(1);
		expect(screen.queryByRole('dialog')).toBeNull();
		await click('Start mission');
		expect(screen.getByRole('dialog')).toHaveTextContent('Changed in another tab');
		await confirm();
		expect(api.command.mock.calls[1][1].expected_version).toBe(2);
		expect(api.command.mock.calls[1][1].command_id).not.toBe(api.command.mock.calls[0][1].command_id);
	});

	it('replays a lost pause receipt without replacing a newer observation', async () => {
		current = record({ state: 'active', version: 4, allowed_actions: ['pause'] });
		const received = record({ state: 'paused', version: 5, allowed_actions: ['resume'] });
		api.command.mockImplementationOnce(async () => {
			current = record({ state: 'cancelled', version: 6, allowed_actions: [], stop_reason: 'Stopped elsewhere' });
			throw new ApiError(503, 'Interrupted');
		}).mockResolvedValueOnce(received);
		render(MissionsView, { missionId: current.id });
		await screen.findByText('Pause', { selector: 'button' });
		await click('Pause');
		await confirm();
		await screen.findByText(/Stopped elsewhere/);
		expect(api.command).toHaveBeenCalledTimes(1);
		await click('Retry same request');
		await screen.findByText(/Pause recorded at version 5/);
		expect(api.command.mock.calls[0]).toEqual(api.command.mock.calls[1]);
		expect(screen.getByText(/Stopped elsewhere/)).toBeInTheDocument();
		expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
	});

	it.each([
		['Change limits or question', 'amend'], ['Close with report', 'close'], ['Cancel mission', 'cancel'],
	] as const)('requires a recorded reason for %s', async (name, action) => {
		current = record({ state: 'blocked', allowed_actions: [action] });
		api.command.mockResolvedValue(current);
		render(MissionsView, { missionId: current.id });
		await fireEvent.click(await screen.findByRole('button', { name }));
		await fireEvent.input(screen.getByLabelText('Reason for this decision'), { target: { value: '   ' } });
		await click('Review changes');
		expect(api.command).not.toHaveBeenCalled();
		expect(screen.getByRole('alert')).toHaveTextContent(/reason/);
		await fireEvent.input(screen.getByLabelText('Reason for this decision'), { target: { value: 'Operator decision' } });
		if (action === 'amend') await fireEvent.input(screen.getByLabelText('Model cost (USD)'), { target: { value: '0.000001' } });
		await click('Review changes');
		await confirm();
		const request: MissionCommand = api.command.mock.calls[0][1];
		expect(request).toMatchObject({ action, expected_version: 1, reason: 'Operator decision' });
		if (action === 'amend') expect(request.limits?.max_cost_microusd).toBe(1);
		else expect(request.limits).toBeUndefined();
	});

	it('allows a receipt check and stop while disabled but never a new dispatch', async () => {
		api.list.mockResolvedValue(history({ enabled: false, disabled_reason: 'This profile is disarmed.' }));
		const reservation_id = 'a'.repeat(32);
		current = record({
			state: 'blocked', allowed_actions: ['resume', 'cancel', 'amend', 'reconcile'], pending_stops: 1,
			usage: { experiments: 1, tokens: 100, pending_tokens: 10, cost_microusd: 7_600_000, pending_microusd: 2_000_000 },
			reservations: [{
				id: reservation_id, route: 'local_fixture', task_id: 7, state: 'held',
				max_tokens: 10, max_cost_microusd: 2_000_000, settled_tokens: null, settled_microusd: null,
				reason: 'Awaiting the original receipt.',
			}],
		});
		api.command.mockRejectedValueOnce(new ApiError(409, 'Conflict', {
			detail: { current, message: 'No matching receipt.' },
		}));
		render(MissionsView, { missionId: current.id });
		await screen.findByText(/Stops awaiting confirmation/);
		for (const name of ['Resume', 'Save draft', 'Change limits', 'Change limits or question']) expect(screen.queryByRole('button', { name })).toBeNull();
		expect(button('Cancel mission')).toBeEnabled();
		const limits = screen.getByRole('region', { name: 'Limits and usage' });
		expect(limits).toHaveTextContent('$0.40');
		expect(limits).toHaveTextContent('Unconfirmed');
		expect(limits).toHaveTextContent('99,890');
		await click('Reconcile usage');
		await fireEvent.input(screen.getByLabelText('Reason for this decision'), { target: { value: 'Check receipt' } });
		await click('Review changes');
		await confirm();
		expect(api.command).toHaveBeenCalledExactlyOnceWith('m1', {
			action: 'reconcile', reservation_id, expected_version: 1, command_id: expect.any(String), reason: 'Check receipt',
		});
		await screen.findByText(/The allowance remains unchanged/);
		expect(screen.queryByText(/This mission changed/)).toBeNull();
	});
});

describe('read recovery', () => {
	it('keeps the original parallel replay readable without assigning it a headless worker', () => {
		const baseline = {
			effective_limit: 2, valid: 22, valid_per_hour: 5.2, cost_per_valid_microusd: 2182,
			failures: 0, duplicates: 0, scan_p95_ms: 44, peak_in_flight: 2,
		};
		const variant = { ...baseline, effective_limit: 4, valid_per_hour: 9.85, peak_in_flight: 4 };
		const pair = { baseline, variant, gain_pct: 89.55 };
		render(SettingsResult, { result: {
			subject: 'setting', summary: 'Original result', simulated: true, rollback_verified: true,
			primary: pair, confirmation: pair,
		} });
		expect(screen.getByText(/Historical simulation/)).toHaveTextContent('every admitted idea could run in parallel');
		expect(screen.getByRole('region', { name: 'Primary workload' })).toHaveTextContent('+89.55%');
		expect(screen.queryByText(/One Strategy Developer ran/)).toBeNull();
		expect(screen.queryByText(/Tasks claimed/)).toBeNull();
	});

	it('keeps a prior replay visible and separates a missing return from skipped runs', async () => {
		current = record({
			state: 'completed', allowed_actions: [], schema_version: 2, subject: 'setting', source: 'synthetic',
			experiments: [{
				id: 'e1', mission_id: 'm1', revision: 1, hypothesis_id: 'h1', state: 'closed',
				claim: 'Four slots improve throughput.', control: 'Two slots.', subject: 'setting',
				schema_version: 2, minimum_trades: null, plan_digest: 'fixed', cutoff: start, prior_observations: 4,
				conclusion: 'untested', reason: 'interrupted', report: null, evidence: [],
				runs: [
					{ scenario: 'primary', leg: 'baseline_first', status: 'measured' },
					{ scenario: 'primary', leg: 'variant_first', status: 'unconfirmed' },
					{ scenario: 'confirmation', leg: 'baseline_first', status: 'skipped' },
					{ scenario: 'confirmation', leg: 'variant_first', status: 'skipped' },
				],
			}],
		});
		render(MissionsView, { missionId: 'm1' });
		const experiment = await screen.findByRole('region', { name: 'Experiment revision 1' });
		expect(experiment).toHaveTextContent('4 earlier measurements were visible');
		expect(experiment).toHaveTextContent('Repeating them adds no independent confirmation.');
		const rows = within(experiment).getByRole('list', { name: 'Declared comparisons' });
		expect(within(rows).getAllByRole('listitem').map(row => row.textContent)).toEqual([
			expect.stringMatching(/Primary · Baseline first\s*Measured/),
			expect.stringMatching(/Primary · Variant first\s*Started · result unconfirmed/),
			expect.stringMatching(/Confirmation · Baseline first\s*Skipped/),
			expect.stringMatching(/Confirmation · Variant first\s*Skipped/),
		]);
		expect(api.command).not.toHaveBeenCalled();
	});

	it('shows a contradicted claim, both samples, units, missing evidence, and linked attempts even with new missions off', async () => {
		api.list.mockResolvedValue(history({ enabled: false, disabled_reason: 'New work is disabled.' }));
		const diagnostics = { early: { trades: 55, marked_open: 0, net_pct: 5 }, later: { trades: 35, marked_open: 2, net_pct: 3 } };
		current = record({
			state: 'completed', allowed_actions: [], stop_reason: 'Stopping rule reached',
			experiments: [{
				id: 'e1', mission_id: 'm1', revision: 2, hypothesis_id: 'h1', state: 'closed', claim, control,
				minimum_trades: 30, plan_digest: 'fixed', cutoff: start, conclusion: 'contradicted', reason: null,
				report: {
					proposed: { trades: 42, marked_open: 1, net_pct: 0.8 }, control: { trades: 45, marked_open: 0, net_pct: 1.1 }, difference_pp: -0.3,
					selection_end: start, preview_trials: 4, summary: 'The filter reduced the result.',
					previews: [{ preview_id: 'preview1', ...diagnostics }],
					measurements: {
						normal: { proposed: diagnostics, control: diagnostics },
						double_cost: { proposed: diagnostics, control: diagnostics },
					},
				},
				evidence: [
					{ kind: 'controls', reference: 'r1', visibility: 'local', as_of: start, missing_reason: 'Input was archived.' },
					{ kind: 'preview', scenario: 'double_cost', leg: 'control', reference: 'preview1', visibility: 'operator', as_of: start, missing_reason: null },
				],
			}],
			attempts: [{
				id: 'A1', step: 'comparison', experiment_id: 'e1', attempt_number: 1, task_id: 12,
				task_display_id: 'T00012', status: 'completed', failure_class: null, started_at: start, ended_at: start,
			}],
		});
		render(MissionsView, { missionId: 'm1' });
		const experiment = await screen.findByRole('region', { name: 'Experiment revision 2' });
		for (const value of ['Contradicted', '42 closes', '45 closes', '+0.8%', '+1.1%', '-0.3 pp', 'Input was archived.', control]) {
			expect(experiment).toHaveTextContent(value);
		}
		expect(screen.getByText(/Stopping rule reached/)).toBeInTheDocument();
		expect(experiment).toHaveTextContent('Later period · Double costs');
		expect(experiment).toHaveTextContent('42 closes · 1 marked open');
		expect(experiment).toHaveTextContent('45 closes · 0 marked open');
		expect(experiment).toHaveTextContent('Only closed trades count toward the minimum sample.');
		expect(experiment).toHaveTextContent('Filtered · +5% · 55 closes · 0 marked open');
		expect(experiment).toHaveTextContent('Later · +3% · 35 closes · 2 marked open');
		expect(screen.getByRole('link', { name: /Open run/ })).toHaveAttribute('href', '/tasks/T00012?returnTo=%2Fagents%3Ftab%3Dmissions%26missionId%3Dm1');
		expect(api.command).not.toHaveBeenCalled();
	});

	it('refreshes late usage at the same mission version, including its original UTC window', async () => {
		current = record({ state: 'cancelled', allowed_actions: [], version: 6, pending_stops: 1 });
		api.events.mockResolvedValueOnce({ items: [], version: 6, next_cursor: '6', has_more: false })
			.mockResolvedValueOnce({ items: [event(7, 'usage_settled')], version: 6, next_cursor: '7', has_more: false });
		render(MissionsView, { missionId: 'm1' });
		await screen.findByText(/Stops awaiting confirmation/);
		current = { ...current, pending_stops: 0, reservations: [{
			id: 'late', task_id: 3, state: 'settled', route: 'local_fixture', max_tokens: 16, max_cost_microusd: 0,
			settled_tokens: 16, settled_microusd: 0, provenance: 'verified_free', requested_at: start,
			settled_at: '2026-01-02T00:00:00+00:00', reason: null,
		}] };
		await vi.advanceTimersByTimeAsync(8_000);
		expect(api.events).toHaveBeenLastCalledWith('m1', '6');
		expect(screen.queryByText(/Stops awaiting confirmation/)).toBeNull();
		const limits = screen.getByRole('region', { name: 'Limits and usage' });
		expect(limits).toHaveTextContent('Verified free');
		expect(limits).toHaveTextContent('Reserved · 2026-01-01 10:00:00 UTC');
		expect(limits).toHaveTextContent('Settled · 2026-01-02 00:00:00 UTC');
		expect(api.command).not.toHaveBeenCalled();
	});

	it('keeps the original attempt and settlement readable if the run was removed', async () => {
		current = record({
			state: 'completed', allowed_actions: [], summary: 'The comparison finished.',
			strategy_id: 'S00012',
			handoff: { strategy_id: 'S00012', workflow_id: 'w42', report_id: 'report11', accepted_at: start, status: 'accepted' },
			experiments: [{
				id: 'e1', mission_id: 'm1', revision: 1, hypothesis_id: 'h1', state: 'closed', claim, control,
				minimum_trades: 30, plan_digest: 'fixed', cutoff: start, conclusion: 'supported_in_scope', reason: null, report: null,
				evidence: [{ kind: 'strategy', reference: 'S00012', visibility: 'local', as_of: start, missing_reason: 'The original strategy is no longer available.' }],
			}],
			attempts: [{
				id: 'a1', task_id: 77, task_display_id: 'T00077', experiment_id: null, step: 'paired',
				attempt_number: 1, status: 'completed', failure_class: null, started_at: start, ended_at: start,
				missing_reason: 'Original task was removed.',
			}],
			reservations: [{
				id: 'r1', task_id: 77, state: 'settled', route: 'local_fixture', max_tokens: 16, max_cost_microusd: 0,
				settled_tokens: 16, settled_microusd: 0, reason: null,
			}],
		});
		render(MissionsView, { missionId: current.id });
		await screen.findByText('The comparison finished.');
		expect(screen.getByRole('region', { name: 'Mission details' })).toHaveTextContent(/S00012 · The original strategy/);
		expect(screen.queryByRole('link', { name: 'S00012' })).toBeNull();
		for (const name of ['Attempts', 'Limits and usage']) {
			const section = screen.getByRole('region', { name });
			expect(section).toHaveTextContent('T00077 · Original task was removed.');
			expect(within(section).queryByRole('link')).toBeNull();
		}
	});

	it('keeps the cursor across lost updates and revokes an open review when the mission changes', async () => {
		api.events.mockResolvedValueOnce({ items: [event(1, 'created')], version: 1, next_cursor: 'a', has_more: false })
			.mockRejectedValueOnce(new TypeError('lost'))
			.mockResolvedValueOnce({ items: [event(1, 'created'), event(2, 'started')], version: 2, next_cursor: 'b', has_more: false });
		render(MissionsView, { missionId: current.id });
		await screen.findByText(/Created · operator/);
		await click('Start mission');
		await vi.advanceTimersByTimeAsync(8_000);
		expect(screen.getByRole('alert')).toHaveTextContent(/Timeline updates/);
		current = record({ state: 'active', version: 2, allowed_actions: ['pause'] });
		await vi.advanceTimersByTimeAsync(8_000);
		expect(api.events.mock.calls).toEqual([['m1', null], ['m1', 'a'], ['m1', 'a']]);
		const list = within(screen.getByRole('region', { name: 'Mission timeline' }));
		expect(list.getAllByRole('listitem')).toHaveLength(2);
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(button('Pause')).toBeEnabled();
		expect(api.command).not.toHaveBeenCalled();
	});

	it('keeps a late reply from replacing a newly selected record', async () => {
		let finish!: (mission: ResearchMission) => void;
		api.get.mockReturnValueOnce(new Promise<ResearchMission>(resolve => { finish = resolve; }));
		const view = render(MissionsView, { missionId: 'm1' });
		await waitFor(() => expect(api.get).toHaveBeenCalledWith('m1'));
		const old = current;
		current = record({ id: 'm2', objective: 'Second question' });
		await view.rerender({ missionId: 'm2' });
		await screen.findByText('Second question');
		finish(old);
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.queryByText(old.objective)).toBeNull();
		expect(api.events).toHaveBeenCalledExactlyOnceWith('m2', null);
	});

	it.each([401, 403])('clears the list and selected private evidence after a %i on reconnect', async status => {
		api.list.mockResolvedValue(history({ items: [current] }));
		api.events.mockRejectedValueOnce(new ApiError(status, 'private text'));
		render(MissionsView, { missionId: 'm1' });
		await screen.findByText(/Operator access/);
		expect(screen.queryAllByText(current.objective)).toHaveLength(0);
		expect(screen.queryByText(/private text/)).toBeNull();
		expect(screen.queryByRole('button', { name: 'Start mission' })).toBeNull();
	});

	it('never substitutes another mission for an invalid or missing deep link', async () => {
		api.list.mockResolvedValue(history({ items: [current] }));
		api.get.mockRejectedValue(new ApiError(404, 'Missing'));
		const view = render(MissionsView, { missionId: '..' });
		await screen.findByText(/Invalid mission link/);
		expect(api.get).not.toHaveBeenCalled();
		await view.rerender({ missionId: 'missing' });
		await screen.findByText(/unavailable on this profile/);
		expect(api.get).toHaveBeenCalledExactlyOnceWith('missing');
		expect(screen.queryByRole('region', { name: 'Mission details' })).toBeNull();
		expect(api.command).not.toHaveBeenCalled();
	});
});

describe('retained comparison evidence', () => {
	it('reads the original costs and question only for a matching frozen revision, without replaying work', async () => {
		const experiment = {
			id: 'prior', mission_id: 'm1', revision: 1, hypothesis_id: 'h1', state: 'closed', claim, control,
			minimum_trades: 30, plan_digest: 'fixed', cutoff: start, conclusion: 'untested' as const, reason: null,
			report: null, evidence: [],
		};
		const scope = { market, timeframe, rule_digest, source: 'synthetic', objective: 'The original demo question' };
		const plan = {
			...scope, rule: 'Take only sideways entries', primary: 'Compare both legs', stop: 'One pair',
			disproof: 'No improvement', causal_timing: 'Next open', cutoff: start, start, later_start: start,
			bars: 3000, warmup: 210, fee_bps: 4.5, slippage_bps: 2, include_funding: true,
			funding_source: 'synthetic', prior_evidence_ids: [],
		};
		current = record({ state: 'paused', experiments: [experiment] });
		api.list.mockResolvedValue(history({ enabled: false }));
		api.experiment.mockResolvedValueOnce({ ...experiment, scope, plan, plan_digest: 'different' })
			.mockResolvedValueOnce({ ...experiment, scope, plan });
		render(MissionsView, { missionId: current.id });
		const section = await screen.findByRole('region', { name: 'Experiment revision 1' });
		await fireEvent.click(within(section).getByText(/Plan and evidence/));
		expect(api.experiment).not.toHaveBeenCalled();
		await click('Read frozen plan');
		await screen.findByText(/does not match this revision/);
		expect(section).not.toHaveTextContent(scope.objective);
		await click('Retry frozen plan');
		await screen.findByText(scope.objective);
		expect(section).toHaveTextContent('4.5 bps fee · 2 bps slippage · Funding included');
		expect(section).toHaveTextContent('3,000 bars after 210 warmup bars');
		await click('Hide frozen plan');
		await click('Read frozen plan');
		expect(api.experiment.mock.calls).toEqual([['prior'], ['prior']]);
		expect(api.command).not.toHaveBeenCalled();
	});

	it('clears private history when access expires during a plan read', async () => {
		current = record({ state: 'completed', experiments: [{
			id: 'prior', mission_id: 'm1', revision: 1, hypothesis_id: 'h1', state: 'closed', claim, control,
			minimum_trades: 30, plan_digest: 'fixed', cutoff: start, conclusion: 'untested', reason: null,
			report: null, evidence: [],
		}] });
		api.experiment.mockRejectedValue(new ApiError(403, 'Forbidden'));
		api.list.mockResolvedValue(history({ items: [current] }));
		render(MissionsView, { missionId: current.id });
		await fireEvent.click(await screen.findByText(/Plan and evidence/));
		await click('Read frozen plan');
		await screen.findByText(/Operator access is required/);
		expect(screen.queryByText(claim)).toBeNull();
		expect(screen.queryByText(current.objective)).toBeNull();
	});

	it('pins a revised scope and requires an explicit decision before a new comparison', async () => {
		current = record({ state: 'paused', allowed_actions: ['amend', 'resume'] });
		api.command.mockResolvedValue(current);
		render(MissionsView, { missionId: current.id });
		await fireEvent.click(await screen.findByRole('button', { name: 'Change limits or question' }));
		await fireEvent.input(screen.getByLabelText('Research question'), { target: { value: 'Recheck at new costs.' } });
		await fireEvent.click(screen.getByRole('radio', { name: 'Synthetic demo' }));
		await fireEvent.input(screen.getByLabelText('Reason for this decision'), { target: { value: 'Use practice data.' } });
		await click('Review changes');
		expect(api.command).not.toHaveBeenCalled();
		expect(screen.getByRole('dialog')).toHaveTextContent('Save a new comparison revision?');
		expect(screen.getByRole('dialog')).toHaveTextContent('Recheck at new costs.');
		await confirm();
		expect(api.command).toHaveBeenCalledExactlyOnceWith('m1', expect.objectContaining({
			action: 'amend', objective: 'Recheck at new costs.', source: 'synthetic', expected_version: 1,
			reason: 'Use practice data.', limits: current.limits,
		}));
	});

	it('never links the replacement owner of a reused strategy number', async () => {
		current = record({
			strategy_id: 'S00012', strategy_missing_reason: 'Original registration is gone.',
			state: 'cancelled', allowed_actions: [],
		});
		render(MissionsView, { missionId: current.id });
		await screen.findByText(/Original registration is gone/);
		expect(screen.queryByRole('link', { name: 'S00012' })).toBeNull();
	});

	it('only offers reconciliation where a trusted receipt has arrived', async () => {
		current = record({
			state: 'blocked', allowed_actions: ['reconcile'],
			reservations: ['held', 'conflict', 'overrun', 'held'].map((state, i) => ({
				id: String(i).repeat(32), task_id: 7, route: 'local_fixture', state,
				max_tokens: 16, max_cost_microusd: 0, settled_tokens: null, settled_microusd: null,
				reason: null, can_reconcile: i === 3,
			})),
		});
		render(MissionsView, { missionId: current.id });
		await screen.findByText(/No provider receipt has arrived/);
		await click('Reconcile usage');
		expect(screen.getByRole('form')).toHaveTextContent('3'.repeat(32));
	});
});

it('keeps a dirty draft inert while the profile is temporarily disabled', async () => {
	const view = render(MissionsView, { missionId: null });
	const input = await screen.findByLabelText('Research question');
	await fireEvent.input(input, { target: { value: 'Preserve my local comparison.' } });
	api.list.mockResolvedValueOnce(history({ enabled: false }));
	await view.component.refresh();
	expect(screen.getByText(/Your unsaved draft stays in this tab/)).toBeVisible();
	expect(screen.getByLabelText('Research question')).toBeDisabled();
	expect(button('Save draft')).toBeDisabled();
	expect(view.component.hasChanges()).toBe(true);
	await view.component.refresh();
	expect(screen.getByLabelText('Research question')).toHaveValue('Preserve my local comparison.');
	expect(button('Save draft')).toBeEnabled();
	expect(api.create).not.toHaveBeenCalled();
});

it('offers the forward check when the week ends without a worker event', async () => {
	current = record({
		subject: 'portfolio', state: 'active', objective: 'Will the issue persist?',
		allowed_actions: ['cancel'], proposal_id: 'a'.repeat(32), proposal_version: 2,
		rule_digest: 'e'.repeat(64),
	});
	render(MissionsView, { missionId: current.id });
	await screen.findByRole('link', { name: 'View paper proposal' });
	expect(screen.queryByRole('button', { name: 'Close with report' })).toBeNull();
	expect(document.body).not.toHaveTextContent(claim);
	current = { ...current, allowed_actions: ['cancel', 'close'] };
	await vi.advanceTimersByTimeAsync(8100);
	expect(await screen.findByRole('button', { name: 'Close with report' })).toBeEnabled();
	expect(api.command).not.toHaveBeenCalled();
});
