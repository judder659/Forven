import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import { getPriorEvidence, type FindingComparison, type PriorEvidencePage, type ResearchFinding } from '$lib/api/researchFindings';
import PriorEvidence from '$lib/components/agents/missions/PriorEvidence.svelte';
import StudyComparison from '$lib/components/agents/discoveries/StudyComparison.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: request,
}));

const finding: ResearchFinding = {
	id: '1'.repeat(64), previous_id: '0'.repeat(64), experiment_id: 'a'.repeat(32), mission_id: 'b'.repeat(32),
	version: 2, revision: 1, subject: 'setting', source: 'synthetic', claim: 'Increased throughput',
	control: 'Two ideas', scope: 'Admission limit replay', summary: 'Both settings produced 20 valid ideas.',
	limitations: [], holds: [], measured_at: '2025-02-22T12:00:00Z', evidence_ids: ['one', 'two'],
	conclusion: 'contradicted', review_id: null, review_version: 1, review_state: 'unreviewed', trusted: false,
};
const page: PriorEvidencePage = {
	mission_id: 'c'.repeat(32), experiment_id: 'd'.repeat(32), as_of: '2025-03-01T12:00:00Z',
	study_count: 3, input_count: 1, related: [{
		finding, relationship: 'supports', shared_input: true, reason: 'Both studies used the same frozen inputs.',
	}],
};
const onDenied = vi.fn();
const open = () => render(PriorEvidence, { missionId: page.mission_id, experimentId: page.experiment_id, onDenied });
const click = () => fireEvent.click(screen.getByRole('button', { name: 'Show prior evidence' }));

beforeEach(() => { request.mockReset(); onDenied.mockReset(); });
afterEach(cleanup);

describe('mission prior evidence', () => {
	it('loads only on demand and links the verified version of another mission', async () => {
		request.mockResolvedValueOnce(page);
		open();
		expect(request).not.toHaveBeenCalled();
		expect(() => getPriorEvidence('..', page.experiment_id)).toThrow();
		expect(() => getPriorEvidence(page.mission_id, 'a/b')).toThrow();
		await click();
		expect(request.mock.calls).toEqual([[
			'/research/missions/' + page.mission_id + '/experiments/' + page.experiment_id + '/prior-evidence',
		]]);
		expect(await screen.findByText(finding.summary)).toBeVisible();
		expect(screen.getByText(/3 earlier studies/)).toHaveTextContent('1 distinct input set');
		expect(screen.getByRole('link')).toHaveAttribute('href',
			'/agents?tab=discoveries&missionId=' + finding.mission_id + '&finding=' + finding.id);
		await fireEvent(window, new Event('blur'));
		expect(screen.queryByText(finding.summary)).toBeNull();
	});

	it('keeps no match distinct from stale and denied responses', async () => {
		request.mockResolvedValueOnce({ ...page, related: [], study_count: 0, input_count: 0 })
			.mockResolvedValueOnce({ ...page, mission_id: 'wrong' }).mockRejectedValueOnce(new ApiError(403, 'private'));
		open();
		await click();
		expect(await screen.findByRole('status')).toHaveTextContent(/No comparable saved study/);
		await fireEvent.click(screen.getByRole('button', { name: 'Hide prior evidence' }));
		await click();
		expect(await screen.findByRole('alert')).toHaveTextContent(/unavailable/);
		expect(screen.queryByText(finding.summary)).toBeNull();
		await click();
		expect(await screen.findByRole('alert')).not.toHaveTextContent('private');
		expect(onDenied).toHaveBeenCalledOnce();
	});

	it('shows the plan and earlier correction without linking a superseded result', async () => {
		const comparison: FindingComparison = {
			anchor: finding, study_count: 1, input_count: 1, conflict: false, coverage: [], related: [],
			explanation: 'No comparable study.', provenance: {
				author: 'simulation-agent', declared_at: page.as_of, metric: 'Distinct ideas per hour',
				sample: 'Four queues', alternative: 'Scheduling effects', question: 'Would another workload differ?',
				conditions: ['Synthetic replies', 'One worker'],
				versions: [
					{ id: finding.previous_id!, version: 1, saved_at: page.as_of, review_version: 1,
						supersedes: null, refines: null, correction_reason: 'scope' },
					{ id: finding.id, version: 2, saved_at: page.as_of, review_version: 3,
						supersedes: finding.previous_id, refines: finding.previous_id, correction_reason: null },
				],
			},
		};
		render(StudyComparison, { comparison, through: '' });
		await fireEvent.click(screen.getByText(/Plan and version history/));
		expect(screen.getByText('Distinct ideas per hour')).toBeVisible();
		expect(screen.getByText(/Supersedes version 1/)).toHaveTextContent(/review record was refined/);
		expect(screen.getByText(/Correction requested for this version/)).toHaveTextContent('Scope');
		expect(screen.getAllByRole('link').every(link => !link.getAttribute('href')?.includes(finding.previous_id!))).toBe(true);
	});
});
