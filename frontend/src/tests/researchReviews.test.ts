import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
import type {
	MissionCapability, MissionExperiment, MissionExperimentDetail, ResearchMission, SettingsStudy,
} from '$lib/api/researchMissions';
import type { ReviewRecord } from '$lib/api/researchReviews';
import MissionsView from '$lib/components/agents/missions/MissionsView.svelte';
import FrozenPlan from '$lib/components/agents/missions/FrozenPlan.svelte';
import { matchedStarts } from '$lib/components/agents/missions/display';

const api = vi.hoisted(() => ({
	goto: vi.fn(), list: vi.fn(), get: vi.fn(), events: vi.fn(), create: vi.fn(), command: vi.fn(),
	experiment: vi.fn(), review: vi.fn(), history: vi.fn(), request: vi.fn(), respond: vi.fn(),
}));
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$lib/api/researchMissions', async original => ({
	...await original<typeof import('$lib/api/researchMissions')>(),
	getResearchMission: api.get, listResearchMissions: api.list, getMissionEvents: api.events,
	createResearchMission: api.create, commandResearchMission: api.command, getMissionExperiment: api.experiment,
}));
vi.mock('$lib/api/researchReviews', () => ({
	getExperimentReview: api.review, getReviewEvents: api.history, requestExperimentReview: api.request, respondToReview: api.respond,
}));

const setting: SettingsStudy = {
	setting: 'research_settings.strategy_creation_max_in_flight', baseline: 2, variant: 4,
};
const study = {
	...setting, rule_digest: 'm'.repeat(64), claim: 'Working on four ideas finishes more valid research.',
	description: 'Replay identical queues in two copies.', control: 'Work on two ideas at a time.',
};
const start = '2026-01-01T10:00:00+00:00';
const baseline = {
	effective_limit: 2, valid: 24, valid_per_hour: 8, cost_per_valid_microusd: 2000, failures: 0, duplicates: 0,
	scan_p95_ms: 45, peak_in_flight: 2, elapsed_min: 180,
};
const variant = { ...baseline, effective_limit: 4, valid_per_hour: 12, peak_in_flight: 4, elapsed_min: 120, scan_p95_ms: 92 };
const primary = { baseline, variant, gain_pct: 50, repeat_gains_pct: [40, 62] };
const experiment: MissionExperiment = {
	schema_version: 2, subject: 'setting', id: 'E1', mission_id: 'M1', revision: 3, hypothesis_id: 'H1',
	state: 'closed', claim: study.claim, control: study.control, minimum_trades: null, plan_digest: 'p'.repeat(64),
	cutoff: start, conclusion: 'inconclusive', reason: 'insufficient_sample',
	report: {
		subject: 'setting', summary: 'Too few valid results in one run.', simulated: true, primary,
		confirmation: { ...primary, gain_pct: null, variant: { ...variant, cost_per_valid_microusd: null, valid: 0, valid_per_hour: null } },
		previews: [{ preview_id: 'receipt-1', baseline, variant, restored_limit: 2 }], rollback_verified: true,
	},
	evidence: ['primary', 'confirmation'].map((scenario, index) => ({
		id: 'cite-' + index, kind: 'preview', reference: 'receipt-' + index, scenario, leg: 'baseline_first',
		as_of: start, visibility: 'operator', missing_reason: null,
	})),
};
const details: MissionExperimentDetail = {
	...experiment,
	scope: {
		objective: 'Which queue is faster?', subject: 'setting', source: 'synthetic', study: setting,
		rule_digest: study.rule_digest, market: null, timeframe: null,
	},
	plan: {
		subject: 'setting', ...setting, rule_digest: study.rule_digest, cutoff: start, source: 'synthetic', prior_evidence_ids: [],
		repeats: 2, minimum_gain_pct: 10, minimum_valid: 10,
		limits: { max_cost_per_valid_microusd: 2500, max_failures: 0, max_duplicates: 0, max_scan_p95_ms: 100 },
		declaration: {
			schema_version: 2, subject: 'setting', primary_outcome: 'Distinct valid results per hour.', minimum_gain: 10,
			author: 'simulation-agent', alternative: 'The apparently faster queue may repeat work.',
			sample: 'Ten per side and repeat.', tradeoffs: 'Scan delay can rise.', disproof: 'Any missed gain.',
			stop: 'Two workloads.', variants: ['baseline', 'variant'], preview_limit: 4,
		},
	},
};
function saved(): ResearchMission {
	return {
		...details.scope, id: 'M1', strategy_id: null, handoff: null, deadline_elapsed: false,
		state: 'completed', version: 4, created_at: start, updated_at: start,
		summary: null, reason: null, stop_reason: null, next_action: 'Inspect the comparison.',
		limits: { max_experiments: 1, max_tokens: 16, max_cost_microusd: 0, deadline: new Date(Date.now() + 36_000_000).toISOString() },
		usage: { experiments: 1, tokens: 16, pending_tokens: 0, cost_microusd: 0, pending_microusd: 0 },
		pending_stops: 0, allowed_actions: [], experiments: [experiment], attempts: [], reservations: [],
	};
}
function reviewed(): ReviewRecord {
	return {
		experiment_id: experiment.id, revision: experiment.revision, plan_digest: experiment.plan_digest!,
		version: 5, packet_digest: 'x'.repeat(64), state: 'reviewed', mode: 'observation', allowed_actions: [],
		reason: null, diagnostics: [{
			code: 'confirmation', status: 'unavailable', message: 'One repeat has no valid results.', required: true,
			value: 0, unit: 'investigations', threshold: 10, evidence_ids: ['cite-1'],
		}],
		evidence_ids: ['cite-0', 'cite-1'], eligible: false, holds: ['confirmation_missing'],
		terms: { provider: 'offline', model: 'fixture', max_tokens: 40, max_cost_microusd: 0, timeout_seconds: 300 },
		review: {
			id: 'review-1', mission_id: 'review-funding', reviewer: '@skeptic', route: 'simulation',
			independence: 'simulated', created_at: start, completed_at: start, summary: 'The confirmation lacks evidence.',
			usage: { tokens: 16, pending_tokens: 0, cost_microusd: 0, pending_microusd: 0 },
			objections: [{
				id: 'O1', kind: 'defect', severity: 'material', claim: 'The effect repeats.',
				rationale: 'One repeat is unusable.', suggested_check: 'Inspect the repeated workload.',
				evidence_ids: ['cite-1'], allowed_actions: ['respond', 'escalated'], responses: [],
			}],
		},
	};
}

const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
const fill = (name: string, value: string) => fireEvent.input(screen.getByLabelText(name), { target: { value } });
const confirm = () => fireEvent.click(screen.getByTestId('desk-confirm-go'));
const open = () => render(MissionsView, { missionId: 'M1' });
const selection = () => screen.getByRole('checkbox', { name: /Cited by reviewer/ });
let capability: MissionCapability;
let mission: ResearchMission;
let record: ReviewRecord;

beforeEach(() => {
	vi.resetAllMocks();
	vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
	capability = {
		claim: 'The volume filter improves net return.', control: 'Without volume filter.',
		market: 'BTC/USDT', timeframe: '4h', rule_digest: 's'.repeat(64),
		provider: 'local_fixture', fixture_tokens: 16, minimum_trades: 30, description: 'Sideways pullbacks only.',
		sources: ['synthetic', 'local'], phase2_enabled: true, settings_study: study,
	};
	record = reviewed();
	mission = saved();
	api.list.mockImplementation(async () => ({ capability, enabled: true, items: [], next_cursor: null, disabled_reason: null }));
	api.get.mockImplementation(async () => mission);
	api.review.mockImplementation(async () => record);
	api.experiment.mockResolvedValue(details);
	api.events.mockResolvedValue({ items: [], version: 4, next_cursor: null, has_more: false });
	api.goto.mockResolvedValue(undefined);
	api.create.mockImplementation(async () => mission);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('settings replay and frozen evidence', () => {
	it('links closed comparisons to their own history without requesting a review', async () => {
		open();
		expect(await screen.findByRole('link', { name: 'View in Discoveries' }))
			.toHaveAttribute('href', '/agents?tab=discoveries&missionId=M1');
		expect(api.request).not.toHaveBeenCalled();
	});

	it('pages through private review decisions only on request and keeps old rounds distinct', async () => {
		const item = {
			review_id: 'review-1', action: 'ask_author', reason: 'Explain the queue delay.', created_at: start,
			sequence: '7', actor: 'operator',
		};
		const page = { experiment_id: 'E1', version: record.version, next_cursor: '7', items: [item] };
		api.history.mockResolvedValueOnce(page).mockResolvedValueOnce({
			...page, next_cursor: null,
			items: [{ ...item, sequence: '4', review_id: 'review-0', action: 'cancel', reason: 'Check the scope.' }],
		});
		open();
		const summary = await screen.findByText('Review history');
		expect(api.history).not.toHaveBeenCalled();
		await fireEvent.click(summary);
		expect(await screen.findByText(item.reason)).toBeVisible();
		await click('Show older review events');
		expect(await screen.findByText('Check the scope.')).toBeVisible();
		expect(screen.getByText('Review · review-0')).toBeVisible();
		expect(api.history.mock.calls).toEqual([['E1', null], ['E1', '7']]);
		expect(api.request).not.toHaveBeenCalled();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('declines a history reply for a different experiment', async () => {
		api.history.mockResolvedValue({
			experiment_id: 'other', version: record.version, items: [{ reason: 'Different experiment' }],
		});
		open();
		await fireEvent.click(await screen.findByText('Review history'));
		expect(await screen.findByText(/The review history changed/)).toBeVisible();
		expect(screen.queryByText('Different experiment')).toBeNull();
	});

	it('explains a measured limitation before review without asking for one', async () => {
		record = { ...pending(), measured_context: [{
			code: 'equal_volume', message: 'A higher rate did not increase useful output.', evidence_ids: ['cite-1'],
		}] };
		open();
		expect(await screen.findByText('Calculated from the saved measurements')).toBeVisible();
		expect(screen.getByText('A higher rate did not increase useful output.')).toBeVisible();
		expect(screen.getByText('Recommendation held')).toBeVisible();
		expect(screen.queryByText('First critique')).toBeNull();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('separates earlier parallel simulations from a corrected negative result on a single worker', async () => {
		const current = experiment.report;
		if (current?.subject !== 'setting') throw new Error('Expected a settings replay');
		const pair = { ...primary, variant: { ...baseline, effective_limit: 4 }, gain_pct: 0, repeat_gains_pct: [0, 0] };
		mission = { ...mission, experiments: [
			{ ...experiment, id: 'E0', revision: 2, conclusion: 'supported_in_scope' },
			{ ...experiment, conclusion: 'contradicted', report: {
				...current, summary: 'Required gain was missed.', primary: pair, confirmation: pair,
				worker_policy: { mode: 'headless', identities: 1, max_running_per_identity: 1, execution_slots: 1, dispatch: 'tick_or_completion', order: 'fifo' },
				resources: { host_slots: 4, tick_minutes: 15, scan_minutes: 5, daily_budget: 12, spend_cap_microusd: 24000, outside_idea_share_pct: 0 },
			} },
		] };
		record = { ...record, diagnostics: ['throughput', 'confirmation'].map(code => ({
			code, status: 'pass', required: true, unit: 'percent', value: 0, threshold: 10,
			message: 'The required gain was missed.', evidence_ids: ['cite-1'],
		})) };
		api.review.mockImplementation(async (id: string) => id === 'E0'
			? { ...record, experiment_id: 'E0', revision: 2, state: 'stale', diagnostics: [] } : record);
		open();
		expect(await screen.findByText(/Historical simulation\./)).toBeVisible();
		expect(screen.getByText(/One Strategy Developer ran one idea at a time/)).toBeVisible();
		expect(screen.getByText(/Independent confirmation requires new workloads/)).toBeVisible();
		expect(screen.queryByText(/jobs started earlier/)).toBeNull();
		expect(screen.getByText('Contradicted')).toBeVisible();
		expect(screen.getByText('Supported in scope')).toBeVisible();
		await fireEvent.click(await screen.findByText(/Evidence checks · 2/));
		expect(screen.getAllByText('Measured')).toHaveLength(2);
		expect(screen.getAllByText('Measured · 0% · Threshold · 10%')).toHaveLength(2);
	});

	it('distinguishes job starts from time spent waiting after admission', async () => {
		const current = experiment.report;
		if (current?.subject !== 'setting') throw new Error('Expected a settings replay');
		const previews = Array.from({ length: 4 }, (_, i) => ({
			preview_id: String(i), restored_limit: 2,
			baseline: { ...baseline, claims: 3, attempts: 3, claim_minutes: [0, 12, 28] },
			variant: { ...variant, claims: 3, attempts: 3, claim_minutes: [0, 10, 30] },
		}));
		const report: typeof current = {
			...current, previews,
			worker_policy: { mode: 'headless', identities: 1, max_running_per_identity: 1, execution_slots: 1, dispatch: 'tick_or_completion', order: 'fifo' },
			resources: { host_slots: 4, tick_minutes: 15, scan_minutes: 5, daily_budget: 12, spend_cap_microusd: 24000, outside_idea_share_pct: 0 },
		};
		expect(matchedStarts({ ...report, worker_policy: undefined })).toBeNull();
		expect(matchedStarts({ ...report, previews: previews.slice(1) })).toBeNull();
		expect(matchedStarts({ ...report, previews: [...previews.slice(1), previews[1]] })).toBeNull();
		for (const claim_minutes of [[0, 10], [0, 30, 10], [-1, 10, 30], [0, NaN, 30]]) {
			const bad = { ...previews[0], variant: { ...previews[0].variant, claim_minutes } };
			expect(matchedStarts({ ...report, previews: [bad, ...previews.slice(1)] })).toBeNull();
		}
		mission = { ...mission, experiments: [{ ...experiment, report }] };
		open();
		expect(await screen.findByText(/4 jobs started earlier, 4 at the same time and 4 later/)).toBeVisible();
		expect(screen.getByText(/Queue wait starts at admission/)).toBeVisible();
	});

	it('shows a negative strategy difference as measured and skips the inapplicable concentration threshold', async () => {
		mission = {
			...mission, subject: 'strategy', study: null, market: 'BTC/USDT', timeframe: '4h', rule_digest: capability.rule_digest,
			experiments: [{ ...experiment, subject: 'strategy', conclusion: 'contradicted', reason: 'no_improvement', report: {
				subject: 'strategy', proposed: { trades: 32, marked_open: 1, net_pct: -2 }, control: { trades: 80, marked_open: 1, net_pct: 2 },
				difference_pp: -4, selection_end: start, summary: 'No improvement.', preview_trials: 2, simulation_count: 4,
			} }],
		};
		const measurement = {
			code: 'comparator', status: 'pass' as const, required: true, unit: 'percentage points', value: -4, threshold: 0,
			message: 'Zero or less contradicts the claim with enough trades.', evidence_ids: ['cite-1'],
		};
		record = { ...record, review: { ...record.review!, objections: [] }, diagnostics: [
			measurement, { ...measurement, code: 'cost_stress', value: -5 },
			{ ...measurement, code: 'concentration', status: 'not_applicable', required: false, value: null,
				message: 'No measured positive edge to attribute to a single week.' },
		] };
		open();
		await fireEvent.click(await screen.findByText(/Evidence checks/));
		expect(screen.getByText('Contradicted')).toBeVisible();
		expect(screen.getAllByText('Measured')).toHaveLength(2);
		expect(screen.getByText('Measured · -4 pp · Threshold · 0 pp')).toBeVisible();
		expect(screen.getByText('Measured · -5 pp · Threshold · 0 pp')).toBeVisible();
		expect(screen.getByText('Not applicable')).toBeVisible();
		expect(screen.queryByText(/Measured · Unavailable/)).toBeNull();
	});

	it('shows only the permitted context fields from the frozen strategy sources', async () => {
		const candidate = { ...experiment, subject: 'strategy' as const, report: null };
		const source = {
			reference: 'HAT-012345abcdef', source_type: 'github', revision: 'a'.repeat(64),
			recorded_at: '2026-01-05T11:12:13+00:00', has_caveats: true, use: 'context_only',
			source_ref: 'https://private.invalid', cached_content: 'private page', caveats: 'private note', claimed_edge: 'private claim',
		};
		const scope = {
			subject: 'strategy', source: 'local', market: 'BTC/USDT', timeframe: '4h', strategy_id: 'S00012', rule_digest: 's'.repeat(64),
		};
		api.experiment.mockResolvedValue({
			...candidate, scope: { ...scope, objective: 'Is the filter useful?' },
			plan: {
				...scope, cutoff: start, declaration: { ...details.plan!.declaration, subject: 'strategy' },
				registered_sources: [
					source, { ...source, source_type: 'paper', reference: 'HAT-abcdef012345', has_caveats: false },
					{ ...source, reference: 'https://private.invalid' }, { ...source, revision: 'private note' },
					{ ...source, source_type: 'private content' }, { ...source, use: 'measurement', reference: 'HAT-111111111111' },
				],
			},
		});
		const view = render(FrozenPlan, { experiment: candidate, onDenied: vi.fn() });
		await click('Read frozen plan');
		expect(await screen.findByText(/Context only/)).toHaveTextContent('no measurements');
		expect(screen.getByText(source.reference).parentElement).toHaveTextContent('GitHub');
		expect(screen.getByText('HAT-abcdef012345').parentElement).toHaveTextContent('Paper');
		expect(screen.getByText(/UTC · Caveats recorded/)).toHaveTextContent('2026-01-05 11:12:13 UTC');
		expect(screen.getByText(/No caveats recorded/)).toBeVisible();
		expect(screen.getAllByText(source.revision)).toHaveLength(2);
		expect(view.container).not.toHaveTextContent(/private|https:|HAT-111111111111/);
		expect(view.container.querySelector('a')).toBeNull();
	});

	it('keeps strategy and setting drafts separate and sends only the selected fixed setting', async () => {
		render(MissionsView, { missionId: null });
		await screen.findByText('Fill demo example');
		await fireEvent.click(screen.getByLabelText('Local data'));
		await fill('Research question', 'A question about markets');
		await fill('Registered strategy ID (optional)', 'S00012');
		await fireEvent.click(screen.getByLabelText('Settings replay'));
		expect(screen.queryByLabelText('Local data')).toBeNull();
		expect(screen.queryByLabelText('Registered strategy ID (optional)')).toBeNull();
		expect(screen.queryByText(/BTC\/USDT/)).toBeNull();
		expect(screen.getByLabelText('Model cost (USD)')).toHaveValue('0');
		await fill('Research question', 'Which queue is faster?');
		await fireEvent.click(screen.getByLabelText('Strategy comparison'));
		expect(screen.getByLabelText('Research question')).toHaveValue('A question about markets');
		expect(screen.getByLabelText('Registered strategy ID (optional)')).toHaveValue('S00012');
		await fireEvent.click(screen.getByLabelText('Settings replay'));
		await click('Save draft');
		expect(api.create).toHaveBeenCalledWith({
			submission_id: expect.any(String), subject: 'setting', source: 'synthetic', study: setting,
			rule_digest: study.rule_digest, objective: 'Which queue is faster?',
			limits: { max_experiments: 1, max_tokens: 16, max_cost_microusd: 0, deadline: expect.stringMatching(/Z$/) },
		});
		expect(api.command).not.toHaveBeenCalled();
	});

	it('keeps the selected draft inert while the feature is off', async () => {
		const view = render(MissionsView, { missionId: null });
		await fireEvent.click(await screen.findByLabelText('Settings replay'));
		capability = { ...capability, phase2_enabled: false, settings_study: null };
		await view.component.refresh();
		expect(await screen.findByText(/Settings replay is unavailable/)).toBeVisible();
		expect(screen.getByRole('button', { name: 'Save draft' })).toBeDisabled();
		expect(view.component.hasChanges()).toBe(true);
		expect(api.create).not.toHaveBeenCalled();
	});

	it('keeps the synthetic source fixed on edits and shows setting-specific start terms', async () => {
		mission = { ...mission, state: 'draft', experiments: [], allowed_actions: ['start', 'edit', 'handoff'] };
		open();
		await screen.findByText('Start mission');
		expect(screen.queryByText('Send for validation')).toBeNull();
		await click('Start mission');
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('2 (control) → 4 (trial)');
		expect(dialog).toHaveTextContent('No changes to your profile');
		expect(dialog).not.toHaveTextContent('volume filter');
		await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
		await click('Edit draft');
		expect(screen.queryByText('Data source')).toBeNull();
		await fill('Research question', 'Do more simultaneous jobs help?');
		await click('Review changes');
		await confirm();
		expect(api.command).toHaveBeenCalledWith('M1', {
			command_id: expect.any(String), action: 'edit', expected_version: 4, objective: 'Do more simultaneous jobs help?', limits: mission.limits,
		});
	});

	it('explains workload sizes, missing metrics, limits, alternative explanations and the frozen criterion', async () => {
		mission = { ...mission, experiments: [{ ...experiment, declaration: details.plan!.declaration }] };
		open();
		const primary = await screen.findByRole('region', { name: 'Primary workload' });
		expect(primary).toHaveTextContent('24 distinct valid results in 180 minutes');
		expect(primary).toHaveTextContent('+50%');
		expect(primary).toHaveTextContent('92 ms');
		const confirmation = screen.getByRole('region', { name: 'Confirmation workload' });
		expect(confirmation).toHaveTextContent('Change per hour · Unavailable');
		expect(confirmation).toHaveTextContent('0 distinct valid results');
		expect(screen.queryByText(/closed trades per leg/)).toBeNull();
		expect(screen.getByText(/The apparently faster queue/)).toBeVisible();
		expect(screen.getByText(/At least 10% more in every pair/)).toBeVisible();
		expect(api.experiment).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByText(/Plan and evidence/));
		await click('Read frozen plan');
		expect(await screen.findByText(/The apparently faster queue/)).toBeInTheDocument();
		expect(screen.getByText(/At least 10% more distinct/)).toBeInTheDocument();
		expect(screen.getByText(/2 of 4 planned receipts/)).toBeInTheDocument();
		expect(screen.getByText(/\$0\.0025 per valid result/)).toBeInTheDocument();
	});

	it('rejects a declaration for another setting pair', async () => {
		api.experiment.mockResolvedValue({ ...details, scope: { ...details.scope, study: { ...setting, variant: 8 } } });
		open();
		await fireEvent.click(await screen.findByText(/Plan and evidence/));
		await click('Read frozen plan');
		expect(await screen.findByText(/does not match this revision/)).toBeVisible();
		expect(screen.queryByText(/The apparently faster queue/)).toBeNull();
	});
});

async function prepareReply() {
	await screen.findByText('Respond to objection 1');
	await click('Respond to objection 1');
	await fireEvent.change(screen.getByLabelText('Response type'), { target: { value: 'respond' } });
	await fill('Reason for response', '  The second trial needs more data.  ');
	await fireEvent.click(selection());
	await click('Check decision');
}
function pending(): ReviewRecord {
	return { ...record, state: 'unreviewed', version: 1, review: null, allowed_actions: ['request'] };
}

function replied(): ReviewRecord {
	const review = record.review!;
	const reply = {
		action: 'respond' as const, actor: 'operator', evidence_ids: ['cite-1'], created_at: start,
		reason: 'The second trial needs more data.',
	};
	return {
		...record, version: record.version + 1, review: { ...review, objections: [
			{ ...review.objections[0], allowed_actions: ['escalated'], responses: [reply] },
		] },
	};
}

describe('saved review discovery', () => {
	const completed = { status: 'completed', open_objections: 0, usage_held: false };
	function listCurrent() {
		api.list.mockImplementation(async () => ({ capability, enabled: true, items: [mission], next_cursor: null, disabled_reason: null }));
	}

	function followReview() {
		api.events.mockImplementation(async () => ({
			items: [], version: mission.version, next_cursor: null, has_more: false,
			review_versions: record.review ? { E1: record.version } : {},
		}));
	}

	it('follows a closed mission outside the history page without polling unchanged review sources', async () => {
		record = pending();
		followReview();
		open();
		await screen.findByText('Request review');
		await vi.advanceTimersByTimeAsync(32_000);
		expect(api.review).toHaveBeenCalledTimes(1);
		record = reviewed();
		await vi.advanceTimersByTimeAsync(8_000);
		expect(await screen.findByText('First critique')).toBeVisible();
		expect(screen.queryByText('Request review')).toBeNull();
		await vi.advanceTimersByTimeAsync(32_000);
		expect(api.review).toHaveBeenCalledTimes(2);
	});

	it('updates only the affected revision when a reply and residual risk leave the same open count', async () => {
		const summary = { ...completed, open_objections: 1 };
		mission = { ...mission, experiments: [
			{ ...experiment, id: 'E0', revision: 2, review_summary: completed },
			{ ...experiment, review_summary: summary },
		] };
		const historical = { ...record, experiment_id: 'E0', revision: 2, state: 'stale', review: null };
		api.review.mockImplementation(async (id: string) => id === 'E0' ? historical : record);
		listCurrent();
		followReview();
		open();
		await screen.findByText('First critique');
		record = replied();
		await vi.advanceTimersByTimeAsync(8_000);
		expect(await screen.findByText('The second trial needs more data.')).toBeVisible();
		const review = record.review!;
		const item = review.objections[0];
		record = { ...record, version: 7, review: { ...review, objections: [
			{ ...item, allowed_actions: [], responses: [...item.responses, {
				action: 'accepted_risk', reason: 'Accepted in a second tab.', actor: 'operator', evidence_ids: ['cite-1'], created_at: start,
			}] },
		] } };
		await vi.advanceTimersByTimeAsync(32_000);
		expect(await screen.findByText('Accepted in a second tab.')).toBeVisible();
		expect(screen.queryByText('Respond to objection 1')).toBeNull();
		expect(api.review.mock.calls.filter(([id]) => id === 'E0')).toHaveLength(1);
		expect(api.review.mock.calls.filter(([id]) => id === 'E1')).toHaveLength(3);
	});

	it('discovers a late receipt without a change in held usage, parent version or review status', async () => {
		mission = { ...mission, experiments: [{ ...experiment, review_summary: { ...completed, status: 'cancelled', usage_held: true } }] };
		record = {
			...record, state: 'blocked', reason: 'Review usage is unconfirmed.', review: {
				...record.review!, summary: null, completed_at: null, objections: [],
				usage: { tokens: 0, cost_microusd: 0, pending_tokens: 40, pending_microusd: 0 },
			},
		};
		listCurrent();
		followReview();
		open();
		await screen.findByText('Review usage is unconfirmed.');
		expect(screen.queryByText('Settle saved review receipt')).toBeNull();
		record = { ...record, version: 6, allowed_actions: ['reconcile'], reason: 'A saved review receipt needs reconciliation.' };
		await vi.advanceTimersByTimeAsync(8_000);
		expect(await screen.findByText('Settle saved review receipt')).toBeVisible();
		expect(api.review).toHaveBeenCalledTimes(2);
		expect(api.request).not.toHaveBeenCalled();
	});

	it('blocks decisions when a review read falls behind the mission cursor', async () => {
		followReview();
		open();
		await screen.findByText('First critique');
		api.review.mockResolvedValueOnce(record);
		record = replied();
		await vi.advanceTimersByTimeAsync(8_000);
		expect(await screen.findByText(/does not match the current experiment and version/)).toBeVisible();
		expect(screen.getByRole('button', { name: 'Respond to objection 1' })).toBeDisabled();
		await click('Refresh review');
		expect(await screen.findByText('The second trial needs more data.')).toBeVisible();
		expect(screen.getByRole('button', { name: 'Respond to objection 1' })).toBeEnabled();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('prioritizes held usage and open objections across revisions without treating completion as approval', async () => {
		mission = { ...mission, experiments: [
			{ ...experiment, id: 'E0', revision: 2, review_summary: { ...completed, usage_held: true, open_objections: 1 } },
			{ ...experiment, review_summary: { ...completed, open_objections: 2 } },
		] };
		listCurrent();
		const view = render(MissionsView, { missionId: null });
		const history = await screen.findByRole('navigation', { name: 'Saved missions' });
		expect(history).toHaveTextContent('Review · Usage held · 3 open objections');
		mission = { ...mission, experiments: [{ ...experiment, review_summary: completed }] };
		await view.component.refresh();
		expect(history).toHaveTextContent('Review run · Completed');
		expect(history).not.toHaveTextContent(/eligible|approved|Usage held|open objection/i);
		mission = { ...mission, experiments: [experiment] };
		await view.component.refresh();
		expect(history).not.toHaveTextContent('Review run');
		expect(api.review).not.toHaveBeenCalled();
	});

	it('uses the existing history poll to notice a new objection without rechecking unchanged evidence', async () => {
		record = pending();
		listCurrent();
		open();
		await screen.findByText('Request review');
		await vi.advanceTimersByTimeAsync(30_000);
		expect(api.review).toHaveBeenCalledTimes(1);
		record = reviewed();
		mission = { ...mission, experiments: [{ ...experiment, review_summary: { ...completed, open_objections: 1 } }] };
		await vi.advanceTimersByTimeAsync(30_000);
		expect(await screen.findByText('First critique')).toBeVisible();
		expect(screen.getByText('Review · 1 open objection')).toBeInTheDocument();
		await vi.advanceTimersByTimeAsync(30_000);
		expect(api.review).toHaveBeenCalledTimes(2);
	});

	it('checks an idle review on window focus and leaves a drafted response alone', async () => {
		open();
		await screen.findByText('First critique');
		record = { ...record, version: 6 };
		window.dispatchEvent(new Event('focus'));
		expect(await screen.findByText(/Reviewed · Review version 6/)).toBeVisible();
		await click('Respond to objection 1');
		await fill('Reason for response', 'Still checking this result.');
		record = { ...record, version: 7 };
		window.dispatchEvent(new Event('focus'));
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.getByLabelText('Reason for response')).toHaveValue('Still checking this result.');
		expect(api.review).toHaveBeenCalledTimes(2);
		expect(api.list).toHaveBeenCalledTimes(2);
	});

	it('clears an expired session on refocus and waits for explicit retry', async () => {
		open();
		await screen.findByText('First critique');
		api.list.mockRejectedValueOnce(new ApiError(403, 'private'));
		window.dispatchEvent(new Event('focus'));
		await screen.findByText(/Operator access is required/);
		window.dispatchEvent(new Event('focus'));
		await vi.advanceTimersByTimeAsync(30_000);
		expect(screen.queryByText('First critique')).toBeNull();
		expect(api.list).toHaveBeenCalledTimes(2);
		expect(api.review).toHaveBeenCalledTimes(1);
	});
});

describe('observation-only evidence review', () => {
	it('shows required holds, links to actual evidence and requires a source specific to the objection', async () => {
		const view = open();
		await screen.findByText('First critique');
		expect(screen.getByText('Recommendation held')).toBeVisible();
		expect(screen.getByText('Confirmation missing')).toBeVisible();
		expect(screen.getByText(/Required evidence unavailable/)).toBeVisible();
		const objection = screen.getByRole('article', { name: 'Objection 1' });
		await fireEvent.click(within(objection).getByRole('button', { name: /Evidence 2/ }));
		expect(screen.getByText('receipt-1').parentElement).toHaveFocus();
		expect(screen.getByText('receipt-1').closest('details')).toHaveAttribute('open');
		expect(screen.getByText(/2 at once · 24 valid/)).toBeVisible();
		await click('Respond to objection 1');
		expect(view.component.hasChanges()).toBe(true);
		expect(screen.queryByRole('option', { name: 'Mark resolved' })).toBeNull();
		expect(screen.queryByRole('option', { name: 'Ask Simulation Agent' })).toBeNull();
		await fireEvent.change(screen.getByLabelText('Response type'), { target: { value: 'escalated' } });
		await fill('Reason for response', '  ');
		await fireEvent.click(screen.getByRole('checkbox', { name: /Evidence 1/ }));
		const check = screen.getByRole('button', { name: 'Check decision' });
		expect(check).toBeDisabled();
		await fill('Reason for response', '  Please inspect this pair.  ');
		expect(check).toBeDisabled();
		await fireEvent.click(selection());
		await fireEvent.click(check);
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('review-1');
		expect(dialog).toHaveTextContent('No rerun, approval or setting change follows');
		expect(dialog).toHaveTextContent('cite-1 · cite-0');
		expect(api.respond).not.toHaveBeenCalled();
		api.respond.mockImplementation(async () => {
			const review = record.review!;
			const reply = {
				actor: 'operator', created_at: start, action: 'escalated' as const, evidence_ids: ['cite-1', 'cite-0'], reason: 'Please inspect this pair.',
			};
			record = { ...record, version: 6, review: { ...review, objections: [
				{ ...review.objections[0], responses: [reply], allowed_actions: [] },
			] } };
			return record;
		});
		await confirm();
		await screen.findByText(/Decision recorded at review version 6/);
		expect(api.respond).toHaveBeenCalledWith('review-1', {
			command_id: expect.any(String), expected_version: 5, action: 'escalated', objection_id: 'O1',
			reason: 'Please inspect this pair.', evidence_ids: ['cite-1', 'cite-0'],
		});
		expect(screen.getByText(/operator · 2026/)).toBeVisible();
		expect(screen.getByText('The confirmation lacks evidence.')).toBeVisible();
		expect(screen.getByText('Recommendation held')).toBeVisible();
		expect(screen.queryByText('Respond to objection 1')).toBeNull();
		expect(view.component.hasChanges()).toBe(false);
		expect(api.command).not.toHaveBeenCalled();
	});

	it('prevents an author request when any one of the original citations is unavailable', async () => {
		const review = record.review!;
		record = { ...record, review: { ...review, objections: [{
			...review.objections[0], evidence_ids: ['cite-1', 'absent'], allowed_actions: ['respond', 'ask_author'],
		}] } };
		open();
		await screen.findByText('Respond to objection 1');
		await click('Respond to objection 1');
		await fireEvent.change(screen.getByLabelText('Response type'), { target: { value: 'ask_author' } });
		await fill('Reason for author request', 'Read the original records.');
		expect(screen.getByText(/The cited evidence is unavailable/)).toBeVisible();
		expect(screen.getByRole('button', { name: 'Check decision' })).toBeDisabled();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it.each(['valid', 'wrong actor', 'partial readback'])('checks the original author’s fixed reply (%s)', async scenario => {
		const review = record.review!;
		const refs = ['cite-1', 'cite-0'];
		record = { ...record, review: { ...review, objections: [{
			...review.objections[0], evidence_ids: refs, allowed_actions: ['respond', 'ask_author', 'escalated'],
		}] } };
		const view = open();
		await screen.findByText('Respond to objection 1');
		await click('Respond to objection 1');
		expect(screen.getByRole('option', { name: 'Respond' })).toBeInTheDocument();
		expect(screen.getByRole('option', { name: 'Ask Simulation Agent' })).toBeInTheDocument();
		await fireEvent.change(screen.getByLabelText('Response type'), { target: { value: 'ask_author' } });
		expect(screen.queryByRole('checkbox')).toBeNull();
		expect(screen.getByText(/original Simulation Agent/)).toHaveTextContent('uses the single reply');
		expect(screen.getByText(/Your reason stays in the audit/)).toBeVisible();
		await fill('Reason for author request', 'Please read the original measurements.');
		await click('Check decision');
		const dialog = screen.getByRole('dialog');
		expect(dialog).toHaveTextContent('cite-1 · cite-0');
		expect(dialog).toHaveTextContent('No model call, spending or new experiment');
		expect(api.respond).not.toHaveBeenCalled();
		const next = replied();
		const item = next.review!.objections[0];
		item.responses[0] = {
			...item.responses[0], actor: scenario === 'wrong actor' ? 'operator' : 'simulation-agent',
			reason: 'The original measurements used two queues.', evidence_ids: scenario === 'partial readback' ? ['cite-1'] : refs,
		};
		api.respond.mockImplementationOnce(async () => {
			if (scenario === 'valid') record = next;
			return next;
		});
		await confirm();
		expect(api.respond).toHaveBeenCalledExactlyOnceWith('review-1', {
			command_id: expect.any(String), expected_version: 5, action: 'ask_author', objection_id: 'O1',
			reason: 'Please read the original measurements.', evidence_ids: refs,
		});
		if (scenario === 'valid') {
			expect(await screen.findByText(/Decision recorded at review version 6/)).toBeVisible();
			expect(screen.getByText(/Responded · Simulation Agent/)).toBeVisible();
			expect(screen.getByText('The original measurements used two queues.')).toBeVisible();
			expect(screen.queryByText('Please read the original measurements.')).toBeNull();
			expect(view.component.hasChanges()).toBe(false);
		} else {
			expect(await screen.findByText(/Review receipt missing/)).toBeVisible();
			expect(screen.queryByText(/Decision recorded/)).toBeNull();
			expect(view.component.hasChanges()).toBe(true);
		}
	});

	it.each(['packet', 'version', 'review', 'actor', 'citation', 'reason', 'action', 'missing reply'])(
		'keeps the exact operator request when a response receipt has an unmatched %s', async mismatch => {
			const view = open();
			await prepareReply();
			const next = replied();
			const item = next.review!.objections[0];
			const reply = item.responses[0];
			if (mismatch === 'packet') next.packet_digest = 'f'.repeat(64);
			if (mismatch === 'version') next.version = record.version;
			if (mismatch === 'review') next.review!.id = 'other';
			if (mismatch === 'actor') reply.actor = 'simulation-agent';
			if (mismatch === 'citation') reply.evidence_ids = ['cite-0'];
			if (mismatch === 'reason') reply.reason = 'Another operator reply.';
			if (mismatch === 'action') reply.action = 'resolved';
			if (mismatch === 'missing reply') item.responses = [];
			api.respond.mockResolvedValueOnce(next);
			await confirm();
			expect(await screen.findByText(/Review receipt missing/)).toBeVisible();
			expect(screen.queryByText(/Decision recorded/)).toBeNull();
			expect(view.component.hasChanges()).toBe(true);
			expect(api.respond).toHaveBeenCalledTimes(1);
		},
	);

	it('keeps an unconfirmed review request when the receipt has no queued review identity', async () => {
		record = pending();
		open();
		await screen.findByText('Request review');
		await click('Request review');
		await fill('Reason for review decision', 'Please check the evidence.');
		await click('Check decision');
		api.request.mockResolvedValueOnce({ ...record, state: 'queued', version: 2, allowed_actions: ['cancel'] });
		await confirm();
		expect(await screen.findByText(/Review receipt missing/)).toBeVisible();
		expect(screen.queryByText(/Decision recorded/)).toBeNull();
		expect(api.request).toHaveBeenCalledTimes(1);
	});

	it('binds a request to the observed evidence digest and free limits, then polls and cancels only when offered', async () => {
		record = pending();
		const view = open();
		await screen.findByText('Request review');
		await click('Request review');
		await fill('Reason for review decision', '  Please check the evidence. ');
		await click('Check decision');
		expect(screen.getByRole('dialog')).toHaveTextContent(record.packet_digest);
		expect(screen.getByRole('dialog')).toHaveTextContent('$0.00');
		expect(screen.getByRole('dialog')).toHaveTextContent('300 seconds');
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(api.request).not.toHaveBeenCalled();
		await click('Check decision');
		api.request.mockImplementationOnce(async () => {
			record = {
				...record, state: 'queued', version: 2, allowed_actions: ['cancel'],
				review: { ...reviewed().review!, completed_at: null, summary: null, objections: [] },
			};
			return record;
		});
		await confirm();
		await screen.findByText(/Queued · Review version 2/);
		expect(api.request).toHaveBeenCalledWith('E1', {
			command_id: expect.any(String), action: 'request', expected_version: 1, packet_digest: record.packet_digest,
			max_tokens: 40, max_cost_microusd: 0, reason: 'Please check the evidence.',
		});
		record = { ...record, state: 'running', version: 3 };
		await vi.advanceTimersByTimeAsync(5_000);
		expect(await screen.findByText(/Running · Review version 3/)).toBeVisible();
		expect(view.component.hasChanges()).toBe(false);
		await click('Cancel review');
		await fill('Reason for review decision', 'Stop the review.');
		await click('Check decision');
		api.request.mockImplementationOnce(async () => {
			record = { ...record, state: 'blocked', version: 4, allowed_actions: [], reason: 'Review cancelled.' };
			return record;
		});
		await confirm();
		await screen.findByText('Review cancelled.');
		expect(api.request).toHaveBeenLastCalledWith('E1', {
			command_id: expect.any(String), action: 'cancel', expected_version: 3, packet_digest: record.packet_digest,
			max_tokens: 40, max_cost_microusd: 0, reason: 'Stop the review.',
		});
	});

	it('keeps a lost response immutable, suppresses duplicate clicks and never retries on refresh', async () => {
		api.respond.mockRejectedValueOnce(new ApiOutcomeUnknownError('POST', '/responses'));
		const view = open();
		await prepareReply();
		const send = screen.getByTestId('desk-confirm-go');
		send.click();
		send.click();
		await screen.findByText(/Review receipt missing/);
		const receipt = replied();
		record = { ...receipt, version: 7 };
		await view.component.refresh();
		await vi.advanceTimersByTimeAsync(10_000);
		expect(api.respond).toHaveBeenCalledTimes(1);
		expect(view.component.hasChanges()).toBe(true);
		expect(screen.getByRole('button', { name: 'Respond to objection 1' })).toBeDisabled();
		api.respond.mockResolvedValueOnce(receipt);
		await click('Retry same review decision');
		expect(api.respond.mock.calls[0]).toEqual(api.respond.mock.calls[1]);
		expect(await screen.findByText(/Decision recorded at review version 6/)).toBeVisible();
		expect(screen.getByText(/Reviewed · Review version 7/)).toBeVisible();
		expect(view.component.hasChanges()).toBe(false);
	});

	it('focuses the conflict message and requires fresh intent after an obsolete response', async () => {
		api.respond.mockImplementationOnce(async () => {
			record = { ...record, version: 6 };
			throw new ApiError(409, 'Stale');
		});
		const view = open();
		await prepareReply();
		await confirm();
		const message = await screen.findByText(/This review changed/);
		await waitFor(() => expect(message.parentElement).toHaveFocus());
		expect(await screen.findByText(/Reviewed · Review version 6/)).toBeVisible();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.queryByText('Retry same review decision')).toBeNull();
		expect(view.component.hasChanges()).toBe(false);
		await click('Respond to objection 1');
		expect(screen.getByLabelText('Reason for response')).toHaveValue('');
		expect(selection()).not.toBeChecked();
	});

	it('dismisses stale confirmation on an updated packet even when the version has not advanced', async () => {
		open();
		await prepareReply();
		record = { ...record, packet_digest: 'y'.repeat(64) };
		await vi.advanceTimersByTimeAsync(5_000);
		expect(await screen.findByText(/This review changed/)).toBeVisible();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('revokes a pending response if the available dispositions change at the same version', async () => {
		open();
		await prepareReply();
		const original = record.review!;
		record = { ...record, review: { ...original, objections: [{ ...original.objections[0], allowed_actions: ['escalated'] }] } };
		await vi.advanceTimersByTimeAsync(5_000);
		expect(await screen.findByText(/This review changed/)).toBeVisible();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('explains missing review evidence even when no evidence digest can be issued', async () => {
		record = { ...pending(), packet_digest: '', reason: 'Only complete comparisons have review evidence.', diagnostics: [] };
		open();
		expect(await screen.findByText('Only complete comparisons have review evidence.')).toBeVisible();
		expect(screen.queryByText('Request review')).toBeNull();
		expect(api.request).not.toHaveBeenCalled();
	});

	it('displays saved reviews with no response, request or setting actions while disabled', async () => {
		capability = { ...capability, phase2_enabled: false, settings_study: null };
		record = { ...record, allowed_actions: ['request'] };
		mission = { ...mission, allowed_actions: ['resume', 'amend'] };
		open();
		await screen.findByText('First critique');
		expect(screen.getByText(/Saved reviews remain readable/)).toBeVisible();
		for (const name of ['Respond to objection 1', 'Request review', 'Resume', 'Change limits']) {
			expect(screen.queryByRole('button', { name })).toBeNull();
		}
		expect(api.request).not.toHaveBeenCalled();
	});

	it.each([true, false])('can settle only the saved review receipt when new work is enabled = %s', async enabled => {
		capability = { ...capability, phase2_enabled: enabled };
		api.list.mockResolvedValue({ capability, enabled, items: [], next_cursor: null, disabled_reason: null });
		record = {
			...record, state: 'blocked', reason: 'A usage receipt is waiting for settlement.', allowed_actions: ['reconcile'],
			review: {
				...record.review!, summary: null, completed_at: null, objections: [],
				usage: { tokens: 0, pending_tokens: 40, pending_microusd: 0, cost_microusd: 0 },
			},
		};
		open();
		await screen.findByText('Settle saved review receipt');
		expect(screen.queryByText('Request review')).toBeNull();
		expect(screen.queryByText('Cancel review')).toBeNull();
		await click('Settle saved review receipt');
		expect(screen.getByText(/settlement may also finalize its saved critique/)).toHaveTextContent('no new request or charge');
		await fill('Reason for review decision', 'Only apply the stored usage.');
		await click('Check decision');
		const modal = screen.getByRole('dialog');
		expect(modal).toHaveTextContent('may finalize the saved critique if the review is still authorized');
		expect(modal).toHaveTextContent('No new request or charge follows');
		expect(modal).toHaveTextContent('Pending tokens 40');
		expect(modal).toHaveTextContent('review-1');
		expect(api.request).not.toHaveBeenCalled();
		api.request.mockImplementationOnce(async () => {
			record = {
				...record, version: 6, allowed_actions: [], state: enabled ? 'reviewed' : 'blocked', reason: 'No further work requested.',
				review: {
					...record.review!, summary: enabled ? 'Saved critique finalized.' : null,
					usage: { ...record.review!.usage, tokens: 40, pending_tokens: 0 },
				},
			};
			return record;
		});
		await confirm();
		await screen.findByText(/Decision recorded at review version 6/);
		expect(api.request).toHaveBeenCalledExactlyOnceWith('E1', {
			action: 'reconcile', command_id: expect.any(String), expected_version: 5, reason: 'Only apply the stored usage.',
			packet_digest: record.packet_digest, max_tokens: 40, max_cost_microusd: 0,
		});
		expect(screen.getByText(/Review usage · 40 tokens/)).toBeVisible();
		expect(!!screen.queryByText('Saved critique finalized.')).toBe(enabled);
		expect(screen.queryByText('Settle saved review receipt')).toBeNull();
		expect(api.command).not.toHaveBeenCalled();
		expect(api.respond).not.toHaveBeenCalled();
	});

	it('never submits an unmatched review or a paid request, and explains unavailable reviewer evidence', async () => {
		record = { ...pending(), revision: 10 };
		open();
		expect(await screen.findByText(/does not match the current experiment/)).toBeVisible();
		expect(screen.queryByText('Request review')).toBeNull();
		record = { ...pending(), revision: 3, state: 'blocked', reason: 'Reviewer unavailable.', terms: { ...record.terms, max_cost_microusd: 5 } };
		await click('Refresh review');
		expect(await screen.findByText('Reviewer unavailable.')).toBeVisible();
		expect(screen.queryByText('Request review')).toBeNull();
	});

	it('purges private evidence if a later review read loses operator access', async () => {
		open();
		await screen.findByText('First critique');
		api.review.mockRejectedValueOnce(new ApiError(403, 'private text'));
		await click('Refresh review');
		await screen.findByText(/Operator access is required/);
		expect(screen.queryByText('First critique')).toBeNull();
		expect(screen.queryByText('Which queue is faster?')).toBeNull();
		expect(screen.queryByText(/private text/)).toBeNull();
	});
});
