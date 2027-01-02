import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import {
	decidePaperProposal, getPaperObservation, listPaperProposals, observePaperPortfolio,
	type PaperPage, type PaperProposal,
} from '$lib/api/researchPortfolio';
import PaperPortfolioView from '$lib/components/agents/discoveries/PaperPortfolioView.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: request,
}));

const item: PaperProposal = {
	id: '1'.repeat(32), version: 3, state: 'open', evidence_digest: '2'.repeat(64),
	expires_at: '2099-01-08T00:00:00Z', mission_id: null, reason: null, prior_decision: null,
	recheck_at: null, stale: false, follow_up: null,
	issue: {
		key: 'overlap:A:B', title: 'Overlap in A and B', eligible: true, route: 'brain',
		start: '2026-01-01', end: '2026-01-15', members: ['A', 'B'], previous_evidence: 'First week evidence',
		evidence: 'Second week evidence', alternative: 'A temporary trend', test: 'Test it',
		control: 'Keep both', prediction: 'Overlap continues', falsifier: 'Opposite positions',
		stop: 'After one week', cost_microusd: 0, authority: 'Research only', contrary: 'None qualified',
		prior_id: '3'.repeat(64), current_id: '4'.repeat(64),
	},
};
const page: PaperPage = {
	items: [item], enabled: true, proposals_enabled: true, reason: null, observation: null, next_cursor: null,
};
const query = new URLSearchParams({ proposal: item.id });
const open = () => render(PaperPortfolioView, { query });
const button = (name: string) => screen.findByRole('button', { name });
const posts = () => request.mock.calls.filter(([, init]) => init?.method === 'POST');
beforeEach(() => request.mockReset().mockResolvedValue(page));
afterEach(cleanup);

describe('paper portfolio API', () => {
	it('whitelists only the reviewed version, evidence digest and decision', async () => {
		await listPaperProposals(new URLSearchParams({ proposal: item.id, version: '3', force: 'true' }));
		await getPaperObservation(item.issue!.prior_id);
		await observePaperPortfolio(true);
		await decidePaperProposal(item);
		await decidePaperProposal(item, 'outside_scope');
		expect(request.mock.calls[0][0]).toBe('/research/proposals?proposal_id=' + item.id + '&version=3');
		expect(request.mock.calls[1][0]).toBe('/research/observations/' + item.issue!.prior_id);
		expect(posts().map(([, init]) => JSON.parse(init.body))).toEqual([
			{ include_previous: true },
			{ expected_version: 3, evidence_digest: item.evidence_digest, action: 'draft' },
			{ expected_version: 3, evidence_digest: item.evidence_digest, action: 'dismiss', reason: 'outside_scope' },
		]);
	});

	it('rejects malformed links and stale decisions without requesting anything', () => {
		expect(() => listPaperProposals(new URLSearchParams('proposal=..'))).toThrow();
		expect(() => listPaperProposals(new URLSearchParams('paperCursor=-1'))).toThrow();
		expect(() => getPaperObservation('../other')).toThrow();
		expect(() => decidePaperProposal({ ...item, stale: true })).toThrow();
		expect(request).not.toHaveBeenCalled();
	});
});

describe('paper portfolio decisions', () => {
	it('explains why the latest week was saved alone without requesting another comparison', async () => {
		render(PaperPortfolioView, { query: new URLSearchParams() });
		await button('Check latest week');
		request.mockResolvedValueOnce({ id: item.issue!.current_id, previous_id: null, previous_changed: true });
		await fireEvent.click(await button('Check latest week'));
		expect(await screen.findByText(/Latest week saved. The previous week changed/)).toBeVisible();
		expect(posts()).toHaveLength(1);
		expect(JSON.parse(posts()[0][1].body)).toEqual({ include_previous: false });
	});

	it('refreshes the decision receipt after contention without repeating the command', async () => {
		open();
		await fireEvent.click(await button('Create mission draft'));
		request.mockRejectedValueOnce(new ApiError(423, 'private')).mockResolvedValueOnce({
			...page, items: [{ ...item, state: 'drafted', mission_id: 'a'.repeat(32), follow_up: 'unresolved' }],
		});
		await fireEvent.click(await button('Create draft'));
		expect(await screen.findByRole('link', { name: 'Open linked mission' })).toBeVisible();
		expect(screen.getByText(/profile is busy/)).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Create mission draft' })).toBeNull();
		expect(posts()).toHaveLength(1);
	});

	it('requires explicit confirmation and never starts the linked draft', async () => {
		open();
		await fireEvent.click(await button('Create mission draft'));
		expect(await screen.findByRole('dialog')).toHaveTextContent('Overlap continues');
		expect(posts()).toHaveLength(0);
		const mid = 'a'.repeat(32);
		request.mockResolvedValueOnce({ state: 'drafted', mission_id: mid }).mockResolvedValueOnce({
			...page, items: [{ ...item, state: 'drafted', mission_id: mid, follow_up: 'unresolved' }],
		});
		await fireEvent.click(await button('Create draft'));
		expect(await screen.findByRole('link', { name: 'Open linked mission' })).toHaveAttribute('href', '/agents?tab=missions&missionId=' + mid);
		expect(screen.getByText(/Forward check · Unresolved/)).toBeVisible();
		expect(posts()).toHaveLength(1);
	});

	it('cannot dismiss without a reason and cancels a review on denial', async () => {
		open();
		expect(await button('Dismiss proposal')).toBeDisabled();
		await fireEvent.change(screen.getByLabelText('Dismissal reason'), { target: { value: 'outside_scope' } });
		await fireEvent.click(await button('Dismiss proposal'));
		expect(await screen.findByRole('dialog')).toHaveTextContent('Outside scope');
		request.mockRejectedValueOnce(new ApiError(403, 'private'));
		await fireEvent(window, new Event('focus'));
		expect(await screen.findByRole('alert')).toHaveTextContent('Operator access');
		expect(document.body).not.toHaveTextContent('private');
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.queryByText('Second week evidence')).toBeNull();
		expect(posts()).toHaveLength(0);
	});

	it('drops changed evidence and never retries an uncertain write automatically', async () => {
		open();
		await fireEvent.click(await button('Create mission draft'));
		request.mockRejectedValueOnce(new Error('private')).mockResolvedValueOnce({
			...page, items: [{ ...item, stale: true, issue: null, evidence_digest: null }],
		});
		await fireEvent.click(await button('Create draft'));
		await waitFor(() => expect(document.body).toHaveTextContent('Evidence changed or expired'));
		expect(screen.queryByText('Overlap in A and B')).toBeNull();
		expect(screen.queryByText('Create mission draft')).toBeNull();
		expect(posts()).toHaveLength(1);
	});

	it('shows an unavailable state on a profile with the integration disabled', async () => {
		request.mockResolvedValueOnce({ ...page, enabled: false, proposals_enabled: false, items: [], reason: 'Paper checks are off.' });
		render(PaperPortfolioView, { query: new URLSearchParams() });
		expect(await screen.findByText('Paper checks are off.')).toBeVisible();
		expect(screen.queryByRole('button')).toBeNull();
		expect(posts()).toHaveLength(0);
	});
});
