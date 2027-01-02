import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import BrainDecisionDetailDrawer from '$lib/components/brain/BrainDecisionDetailDrawer.svelte';

const api = vi.hoisted(() => ({ getBrainDecision: vi.fn(), getResearchDecision: vi.fn() }));
vi.mock('$lib/api/brain', () => ({ getBrainDecision: api.getBrainDecision }));
vi.mock('$lib/api/researchPolicy', () => ({ getResearchDecision: api.getResearchDecision }));

const key = 'a'.repeat(32);
const mission = 'b'.repeat(32);
const record = {
	id: key, brain_id: 7, scope: 'synthetic', mode: 'assisted', version: 1, state: 'pending',
	policy_version: 2, actionable: true, evidence_digest: 'f'.repeat(64), source_version: 3,
	changed_at: '2026-01-01T00:00:00Z', source_at: '2026-01-01T00:00:00Z',
	history: [{ version: 1, state: 'pending' }], mission_id: null, outcome: null,
	plan: { question: 'Compare volume?', control: 'Fixed volume', reason: 'Test', alternative: 'Skip', stop: 'One pair', max_microusd: 0, max_tokens: 16 }
};

async function open(cycle = 'research-' + key, status = 'pending') {
	api.getBrainDecision.mockResolvedValue({ id: 7, cycle_id: cycle, outcome_display: status, decision: { decision_id: key }, linked_tasks: [] });
	render(BrainDecisionDetailDrawer, { decisionId: 7, onClose: vi.fn() });
	await screen.findByText('Cycle');
}

afterEach(() => {
	cleanup();
	vi.resetAllMocks();
});

describe('Brain research answers', () => {
	it('ignores unrelated Brain cycles even if the JSON contains a research ID', async () => {
		await open('B43');
		expect(screen.queryByText('Why this research?')).toBeNull();
		expect(api.getResearchDecision).not.toHaveBeenCalled();
	});

	it('reads only the selected decision on demand, cites it and sends review back to Decisions', async () => {
		api.getResearchDecision.mockResolvedValue(record);
		await open();
		expect(api.getResearchDecision).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByText('Why this research?'));
		await screen.findByText('Control · Fixed volume');
		expect(api.getResearchDecision).toHaveBeenCalledExactlyOnceWith(key);
		screen.getByText(/Decision #7 v1 .*Policy v2/);
		screen.getByText(/Evidence v3/);
		await fireEvent.click(screen.getByText('What can I do?'));
		expect((await screen.findByRole('link')).getAttribute('href')).toBe('/agents#decisions');
	});

	it('separates execution status, the historical comparison and today’s settings', async () => {
		api.getResearchDecision.mockResolvedValue({
			...record, scope: 'queue_replay', mission_id: mission, state: 'completed', outcome: 'contradicted',
			history: [{ version: 1, state: 'completed' }], actionable: false, declinable: false,
			setting_diff: { setting: 'max_in_flight', baseline: 2, variant: 4, current: 2, stale: true,
				reason: 'Daily budget changed.', uncertainty: 'Simulated.' },
		});
		await open('research-' + key, 'completed');
		expect(screen.getByText('Research status · Completed')).toBeVisible();
		expect(api.getResearchDecision).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByText('What happened?'));
		expect(await screen.findByText('Mission result · Contradicted')).toBeVisible();
		expect(screen.getByText(/Daily budget changed/)).toHaveTextContent('Do not apply this result');
	});

	it('points to decline when the selected worker cannot accept', async () => {
		api.getResearchDecision.mockResolvedValue({ ...record, actionable: false, declinable: true });
		await open();
		await fireEvent.click(screen.getByText('What can I do?'));
		expect(await screen.findByRole('link', { name: 'Review and decline in Decisions' })).toHaveAttribute('href', '/agents#decisions');
	});

	it('drops mismatched or unavailable answers and clears a previous answer before retry', async () => {
		api.getResearchDecision.mockResolvedValueOnce(record)
			.mockResolvedValueOnce({ ...record, brain_id: 8 })
			.mockResolvedValueOnce({ ...record, version: 2 })
			.mockRejectedValueOnce(new Error('private diagnostic'));
		await open();
		await fireEvent.click(screen.getByText('Why this research?'));
		await screen.findByText('Compare volume?');
		for (let i = 0; i < 3; i++) {
			await fireEvent.click(screen.getByText('Why this research?'));
			await screen.findByText(/Could not verify/);
			expect(screen.queryByText('Compare volume?')).toBeNull();
			expect(screen.queryByText('private diagnostic')).toBeNull();
		}
	});

	it('treats held receipts as unknown, links the exact mission and ignores a late answer', async () => {
		let resolve!: (value: typeof record) => void;
		api.getResearchDecision.mockReturnValueOnce(new Promise<typeof record>(done => { resolve = done; }))
			.mockResolvedValueOnce({ ...record, mission_id: mission, receipt_hold: true, usage: { cost_microusd: 0 } });
		await open();
		await fireEvent.click(screen.getByText('Why this research?'));
		await fireEvent.click(screen.getByText('What did it cost?'));
		await screen.findByText('Mission spend is unknown.');
		resolve(record);
		expect((await screen.findByRole('link')).getAttribute('href')).toBe('/agents?tab=missions&missionId=' + mission);
		expect(screen.queryByText('Compare volume?')).toBeNull();
	});
});
