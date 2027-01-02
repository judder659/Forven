import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
import {
	compareResearchFindings, getResearchFinding, importResearchFindings, listResearchFindings, previewResearchFindings,
	rebuildFindingIndex, requestFindingCorrection, type FindingComparison, type FindingPage, type FindingPreview, type ResearchFinding,
} from '$lib/api/researchFindings';
import DiscoveriesView from '$lib/components/agents/discoveries/DiscoveriesView.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: request,
}));

const item: ResearchFinding = {
	id: '1'.repeat(64), version: 2, previous_id: '0'.repeat(64), mission_id: 'a'.repeat(32),
	experiment_id: 'b'.repeat(32), revision: 3, subject: 'strategy', source: 'synthetic',
	claim: 'Adding a filter improves the result.', control: 'The original rule.',
	conclusion: 'contradicted', summary: 'Filtered 42 closes, control 45 closes. Difference −0.3 pp.',
	scope: 'BTC/USDT · Four hour bars', limitations: ['No forward evidence.'],
	evidence_ids: ['first-measurement', 'second-measurement'], review_id: 'r1',
	review_version: 5, review_state: 'reviewed', holds: ['Observation only.'],
	measured_at: '2026-01-01T14:00:00Z', trusted: false,
};
const page: FindingPage = {
	items: [], next_cursor: null, enabled: true, disabled_reason: null,
	publication_hold: 'Independent review is unavailable.',
};
const preview: FindingPreview = {
	items: [item], preview_digest: 'd'.repeat(64), unchanged: 2, unavailable: 1, next_cursor: null,
};
const path = '/research/findings';
const open = (missionId: string | null = null, findingId: string | null = null, savedThrough: string | null = null) =>
	render(DiscoveriesView, { missionId, findingId, savedThrough });
const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
const writes = () => request.mock.calls.filter(([, init]) => init?.method === 'POST');

beforeEach(() => { request.mockReset().mockResolvedValue(page); });
afterEach(cleanup);

describe('private research history', () => {
	it('keeps malformed links out of the API and never imports a search instead of the previewed page', async () => {
		for (const id of ['', 'preview', 'import', '..', 'x/y', 'a'.repeat(65)]) {
			expect(() => getResearchFinding(id)).toThrow();
			expect(() => compareResearchFindings(id)).toThrow();
			expect(() => requestFindingCorrection(id, 'scope')).toThrow();
		}
		expect(() => listResearchFindings({ mission_id: '..' })).toThrow();
		const filters = { q: 'scope', subject: 'setting' as const, as_of: item.measured_at, cursor: 'x&', limit: 8 };
		await previewResearchFindings(filters);
		await importResearchFindings(filters, preview.preview_digest);
		expect(request.mock.calls).toEqual([
			[path + '/preview?limit=8&cursor=x%26'],
			[path + '/import', { method: 'POST', body: JSON.stringify({
				limit: 8, cursor: 'x&', preview_digest: preview.preview_digest,
			}) }],
		]);
	});

	it('offers an unfiltered way back from a malformed mission link without reading it', async () => {
		open('..');
		expect(await screen.findByRole('alert')).toHaveTextContent(/Check the link/);
		expect(screen.getByRole('link', { name: 'All discoveries' })).toHaveAttribute('href', '/agents?tab=discoveries');
		expect(request).not.toHaveBeenCalled();
	});

	it('keeps the pilot off and offers only a link to the source when disabled', async () => {
		request.mockResolvedValue({ ...page, enabled: false, disabled_reason: 'Disarmed paper profile required.', items: [item] });
		open();
		expect(await screen.findByText('Disarmed paper profile required.')).toBeVisible();
		expect(screen.getByRole('link', { name: 'View source missions' })).toHaveAttribute('href', '/agents?tab=missions');
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByRole('button')).toBeNull();
		expect(request.mock.calls).toEqual([[path + '?limit=10']]);
	});

	it('previews changes pagewise, skips an unchanged page and saves only the explicitly reviewed page', async () => {
		const scope = 'limit=10&mission_id=' + item.mission_id;
		request.mockResolvedValueOnce(page)
			.mockResolvedValueOnce({ ...preview, items: [], next_cursor: 'a+/&' })
			.mockResolvedValueOnce({ ...preview, next_cursor: 'b' })
			.mockResolvedValueOnce({ saved: 1 })
			.mockResolvedValueOnce({ ...page, items: [item] })
			.mockResolvedValueOnce({ ...preview, items: [] });
		open(item.mission_id);
		expect(await screen.findByText(/No saved results yet/)).toBeVisible();
		expect(screen.getByText(page.publication_hold)).toBeVisible();
		await click('Check for new results');
		expect(await screen.findByText(/No new results on this page/)).toHaveTextContent(/2 unchanged · 1 unavailable/);
		expect(screen.queryByRole('button', { name: 'Save this page' })).toBeNull();
		await click('Next preview');
		expect(await screen.findByText(item.summary)).toBeVisible();
		expect(screen.getByText('Updated version')).toBeVisible();
		expect(writes()).toHaveLength(0);
		await click('Save this page');
		expect(await screen.findByText('Saved 1 result to history.')).toBeVisible();
		expect(screen.getByRole('link', { name: 'View details' })).toHaveAttribute('href',
			'/agents?tab=discoveries&missionId=' + item.mission_id + '&finding=' + item.id);
		await click('Next preview');
		await screen.findByText(/No new results on this page/);
		expect(request.mock.calls).toEqual([
			[path + '?' + scope], [path + '/preview?' + scope], [path + '/preview?' + scope + '&cursor=a%2B%2F%26'],
			[path + '/import', { method: 'POST', body: JSON.stringify({
				limit: 10, mission_id: item.mission_id, cursor: 'a+/&', preview_digest: preview.preview_digest,
			}) }],
			[path + '?' + scope], [path + '/preview?' + scope + '&cursor=b'],
		]);
	});

	it('carries an applied search and opaque cursor between pages and resets the cursor for new filters', async () => {
		request.mockResolvedValueOnce(page).mockResolvedValueOnce({ ...page, next_cursor: item.id, items: [item] });
		open();
		await fireEvent.input(await screen.findByRole('searchbox', { name: 'Search history' }), { target: { value: '  filter & x ' } });
		await fireEvent.change(screen.getByRole('combobox', { name: 'Subject' }), { target: { value: 'strategy' } });
		await fireEvent.change(screen.getByRole('combobox', { name: 'Outcome' }), { target: { value: 'contradicted' } });
		await fireEvent.input(screen.getByLabelText('Saved through (UTC)'), { target: { value: '2026-02-28' } });
		await click('Search');
		await screen.findByText(item.summary);
		expect(screen.getByRole('link', { name: 'View details' })).toHaveAttribute('href',
			'/agents?tab=discoveries&finding=' + item.id + '&savedThrough=2026-02-28');
		expect(screen.getByText(/Superseded or withdrawn/)).toHaveTextContent('2026-02-28 UTC');
		const filters = '&subject=strategy&conclusion=contradicted&q=filter+%26+x&as_of=2026-02-28T23%3A59%3A59.999999Z';
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10' + filters);
		await click('Next');
		await screen.findByText('Page 2');
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10&cursor=' + item.id + filters);
		await click('Clear filters');
		await screen.findByText(/No saved results yet/);
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10');
		expect(writes()).toHaveLength(0);
	});

	it('presents verifiable detail and hides it after revocation without exposing provider messages', async () => {
		request.mockResolvedValueOnce(item).mockRejectedValueOnce(new ApiError(403, 'Private diagnostic'));
		const view = open(null, item.id);
		expect(await screen.findByText(item.claim)).toBeVisible();
		expect(screen.getByRole('heading', { name: 'Claim tested ' + item.claim })).toBeVisible();
		expect(screen.getByText(item.control)).toBeVisible();
		expect(screen.getByText(item.holds[0])).toBeVisible();
		expect(screen.getByText(item.limitations[0])).toBeVisible();
		expect(screen.getByText('0 trusted findings')).toBeVisible();
		expect(screen.getByRole('link', { name: 'Open mission' })).toHaveAttribute('href', '/agents?tab=missions&missionId=' + item.mission_id);
		await fireEvent.click(screen.getByText('Evidence and versions'));
		expect(screen.getByText(item.evidence_ids[1])).toBeVisible();
		expect(screen.getByText(item.previous_id!)).toBeVisible();
		await view.component.refresh();
		expect(await screen.findByRole('alert')).toHaveTextContent(/Operator access/);
		expect(screen.queryByText('Private diagnostic')).toBeNull();
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByText(item.evidence_ids[1])).toBeNull();
		expect(request.mock.calls).toEqual([[path + '/' + item.id], [path + '/' + item.id]]);
	});

	it('restarts at the first page after a withdrawn cursor and offers a narrower path on timeout', async () => {
		request.mockResolvedValueOnce(page)
			.mockResolvedValueOnce({ ...page, next_cursor: item.id, items: [item] })
			.mockRejectedValueOnce(new ApiError(409, 'private'))
			.mockRejectedValueOnce(new ApiError(408, 'private')).mockResolvedValueOnce(page);
		open();
		await fireEvent.input(await screen.findByRole('searchbox'), { target: { value: 'filter' } });
		await click('Search');
		await click('Next');
		expect(await screen.findByRole('alert')).toHaveTextContent(/page changed/);
		expect(screen.queryByText(item.claim)).toBeNull();
		await click('Restart search');
		expect(await screen.findByRole('alert')).toHaveTextContent(/verification timed out/);
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10&q=filter');
		expect(screen.getByRole('link', { name: 'View source missions' })).toHaveAttribute('href', '/agents?tab=missions');
		await click('Clear filters');
		await screen.findByText(/No saved results yet/);
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10');
		expect(writes()).toHaveLength(0);
	});

	it('rejects mismatched source or version and handles a stale direct link', async () => {
		request.mockResolvedValueOnce(item).mockResolvedValueOnce(item).mockRejectedValueOnce(new ApiError(404, 'sensitive'));
		const view = open('other', item.id);
		expect(await screen.findByRole('alert')).toHaveTextContent(/record is unavailable/);
		await view.rerender({ missionId: item.mission_id, findingId: 'e'.repeat(64) });
		expect(await screen.findByRole('alert')).toHaveTextContent(/record is unavailable/);
		await click('Retry read');
		expect(await screen.findByRole('alert')).toHaveTextContent(/record is unavailable/);
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByText('sensitive')).toBeNull();
	});

	it('ignores a late preview from a previously selected mission', async () => {
		let complete!: (data: FindingPreview) => void;
		request.mockResolvedValueOnce(page).mockReturnValueOnce(new Promise<FindingPreview>(resolve => { complete = resolve; }));
		const view = open(item.mission_id);
		await click('Check for new results');
		await screen.findByText('Checking comparisons…');
		await view.rerender({ missionId: 'other', findingId: null });
		await screen.findByText(/No saved results yet/);
		complete(preview);
		await waitFor(() => expect(screen.queryByText(item.claim)).toBeNull());
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10&mission_id=other');
		expect(screen.queryByRole('button', { name: 'Save this page' })).toBeNull();
	});

	it('rechecks the same preview page once on return and requires a new decision if it changed', async () => {
		const next = { ...preview, next_cursor: '19' };
		const changed = { ...preview, items: [{ ...item, summary: 'Changed comparison.' }], preview_digest: 'b'.repeat(64) };
		request.mockResolvedValueOnce(page).mockResolvedValueOnce(next).mockResolvedValueOnce(preview)
			.mockResolvedValueOnce(preview).mockResolvedValueOnce(changed).mockResolvedValueOnce(changed);
		open(item.mission_id);
		await click('Check for new results');
		await click('Next preview');
		await screen.findByText(item.summary);
		await fireEvent(window, new Event('focus'));
		await fireEvent(document, new Event('visibilitychange'));
		expect(await screen.findByRole('button', { name: 'Save this page' })).toBeVisible();
		expect(request).toHaveBeenCalledTimes(4);
		window.dispatchEvent(new Event('blur'));
		document.dispatchEvent(new Event('visibilitychange'));
		expect(await screen.findByRole('alert')).toHaveTextContent(/results changed/);
		expect(screen.queryByRole('button', { name: 'Save this page' })).toBeNull();
		expect(screen.queryByText(item.summary)).toBeNull();
		expect(screen.queryByText('Changed comparison.')).toBeNull();
		await click('Recheck preview');
		expect(await screen.findByText('Changed comparison.')).toBeVisible();
		const endpoint = path + '/preview?limit=10&mission_id=' + item.mission_id + '&cursor=19';
		expect(request.mock.calls.slice(2)).toEqual([[endpoint], [endpoint], [endpoint], [endpoint]]);
		expect(writes()).toHaveLength(0);
	});

	it('preserves the next preview and unapplied filter drafts, skipping refocus during a save', async () => {
		let finish!: (result: { saved: number }) => void;
		request.mockResolvedValueOnce(page).mockResolvedValueOnce({ ...preview, next_cursor: '27' })
			.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce(page).mockResolvedValueOnce(page).mockResolvedValueOnce(preview);
		open();
		await click('Check for new results');
		await click('Save this page');
		await screen.findByText(/Saving this page/);
		window.dispatchEvent(new Event('focus'));
		expect(request).toHaveBeenCalledTimes(3);
		finish({ saved: 1 });
		await screen.findByText('Saved 1 result to history.');
		await fireEvent.input(screen.getByRole('searchbox'), { target: { value: 'in progress' } });
		await fireEvent.change(screen.getByLabelText('Subject'), { target: { value: 'setting' } });
		await fireEvent(document, new Event('visibilitychange'));
		expect(await screen.findByRole('searchbox')).toHaveValue('in progress');
		expect(screen.getByLabelText('Subject')).toHaveValue('setting');
		expect(request).toHaveBeenLastCalledWith(path + '?limit=10');
		await click('Next preview');
		expect(request).toHaveBeenLastCalledWith(path + '/preview?limit=10&cursor=27');
		expect(writes()).toHaveLength(1);
	});

	it('checks side-by-side detail on focus and removes denied data without overlapping an active read', async () => {
		let finish!: (detail: ResearchFinding) => void;
		request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockRejectedValueOnce(new ApiError(403, 'private reason'));
		open(null, item.id);
		await screen.findByText(/Reading history/);
		window.dispatchEvent(new Event('focus'));
		expect(request).toHaveBeenCalledTimes(1);
		finish(item);
		await screen.findByText(item.claim);
		window.dispatchEvent(new Event('focus'));
		expect(await screen.findByRole('alert')).toHaveTextContent(/Operator access/);
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByText('private reason')).toBeNull();
		expect(request).toHaveBeenCalledTimes(2);
	});

	it.each([true, false])('rejects a pre-hide detail resolving before return = %s', async (early) => {
		let finish!: (detail: ResearchFinding) => void;
		let deny!: (error: ApiError) => void;
		request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockReturnValueOnce(new Promise((_, reject) => { deny = reject; }));
		open(null, item.id);
		await screen.findByText(/Reading history/);
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		try {
			await fireEvent(document, new Event('visibilitychange'));
			if (early) finish(item);
			await fireEvent(window, new Event('focus'));
			expect(request).toHaveBeenCalledTimes(1);
			expect(screen.queryByText(item.claim)).toBeNull();
		} finally {
			hidden.mockRestore();
		}
		await fireEvent(document, new Event('visibilitychange'));
		await fireEvent(window, new Event('focus'));
		expect(request.mock.calls).toEqual([[path + '/' + item.id], [path + '/' + item.id]]);
		if (!early) finish(item);
		await fireEvent(window, new Event('focus'));
		expect(screen.queryByText(item.claim)).toBeNull();
		deny(new ApiError(403, 'private'));
		expect(await screen.findByRole('alert')).toHaveTextContent('Operator access');
		expect(writes()).toHaveLength(0);
	});

	it('defers the read after a hidden save and never repeats the write', async () => {
		let finish!: (result: { saved: number }) => void;
		request.mockResolvedValueOnce(page).mockResolvedValueOnce(preview)
			.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockRejectedValueOnce(new ApiError(403, 'private'));
		open();
		await click('Check for new results');
		await click('Save this page');
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		try {
			await fireEvent(document, new Event('visibilitychange'));
			finish({ saved: 1 });
			await screen.findByText(/Reading history/);
			expect(request).toHaveBeenCalledTimes(3);
		} finally {
			hidden.mockRestore();
		}
		await fireEvent(document, new Event('visibilitychange'));
		expect(await screen.findByRole('alert')).toHaveTextContent('Operator access');
		expect(request).toHaveBeenCalledTimes(4);
		expect(writes()).toHaveLength(1);
	});

	it('waits until visible to recheck a preview and clears its data and actions on denial', async () => {
		request.mockResolvedValueOnce(page).mockResolvedValueOnce(preview)
			.mockRejectedValueOnce(new ApiError(401, 'private reason'));
		open();
		await click('Check for new results');
		await screen.findByText(item.claim);
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		try {
			await fireEvent(document, new Event('visibilitychange'));
			await fireEvent(window, new Event('focus'));
			expect(request).toHaveBeenCalledTimes(2);
		} finally {
			hidden.mockRestore();
		}
		await fireEvent(document, new Event('visibilitychange'));
		expect(await screen.findByRole('alert')).toHaveTextContent(/Operator access/);
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByText('private reason')).toBeNull();
		expect(screen.queryByRole('button', { name: 'Save this page' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Recheck preview' })).toBeNull();
		expect(writes()).toHaveLength(0);
	});

	it.each([
		[new ApiError(409, 'private'), /results changed/],
		[new ApiOutcomeUnknownError('POST', path + '/import'), /Save unconfirmed/],
	] as const)('requires a new preview if an import fails with %s', async (error, pattern) => {
		request.mockResolvedValueOnce(page).mockResolvedValueOnce(preview).mockRejectedValueOnce(error)
			.mockResolvedValueOnce({ ...preview, items: [] });
		open();
		await click('Check for new results');
		await click('Save this page');
		expect(await screen.findByRole('alert')).toHaveTextContent(pattern);
		expect(screen.queryByRole('button', { name: 'Save this page' })).toBeNull();
		expect(screen.queryByText(item.claim)).toBeNull();
		await click('Recheck preview');
		await screen.findByText(/No new results on this page/);
		expect(writes()).toHaveLength(1);
	});
});

describe('comparing saved studies', () => {
	const other: ResearchFinding = {
		...item, id: '2'.repeat(64), mission_id: 'c'.repeat(32), experiment_id: 'd'.repeat(32),
		conclusion: 'supported_in_scope', summary: 'Filtered 37 closes, control 41 closes. Difference +1 pp.',
	};
	const comparison: FindingComparison = {
		anchor: item, study_count: 3, input_count: 2, conflict: true,
		coverage: [
			{ outcome: 'supported_in_scope', studies: 1, reviewed: 1, flagged: 0 },
			{ outcome: 'contradicted', studies: 2, reviewed: 1, flagged: 1 },
			{ outcome: 'inconclusive', studies: 0, reviewed: 0, flagged: 0 },
		],
		explanation: 'Repeats share inputs. Different samples may overlap.',
		related: [
			{ finding: other, relationship: 'contradicts', shared_input: false, reason: 'The studies reached opposite conclusions.' },
			{
				finding: { ...item, id: '3'.repeat(64), mission_id: 'e'.repeat(32), experiment_id: 'f'.repeat(32) },
				relationship: 'supports', shared_input: true, reason: 'Both studies reached the same conclusion.',
			},
		],
	};
	const detailPath = path + '/' + item.id;
	const cutoff = '?as_of=2026-02-28T23%3A59%3A59.999999Z';

	it('loads contrary evidence only on request, retains the date across missions and rechecks both sides on focus', async () => {
		request.mockResolvedValueOnce(item).mockResolvedValueOnce(comparison)
			.mockRejectedValueOnce(new ApiError(403, 'private source'));
		open(item.mission_id, item.id, '2026-02-28');
		await screen.findByText(item.summary);
		expect(request.mock.calls).toEqual([[detailPath + cutoff]]);
		expect(screen.getByRole('link', { name: 'Back to history' })).toHaveAttribute('href',
			'/agents?tab=discoveries&missionId=' + item.mission_id + '&savedThrough=2026-02-28');
		await click('Compare studies');
		const region = await screen.findByRole('region', { name: 'Study comparison' });
		for (const text of [item.summary, other.summary, '3 studies in scope', '2 distinct input sets',
			'Conflicting results', comparison.explanation, comparison.related[0].reason]) expect(region).toHaveTextContent(text);
		await fireEvent.click(screen.getByText('Review coverage by outcome'));
		expect(screen.getByText('1 of 2 reviewed · 1 flagged')).toBeVisible();
		expect(screen.getByText('No studies in scope')).toBeVisible();
		expect(screen.getByRole('link', { name: 'View related result' })).toHaveAttribute('href',
			'/agents?tab=discoveries&finding=' + other.id + '&savedThrough=2026-02-28');
		expect(screen.queryByRole('button', { name: 'Flag for correction' })).toBeNull();
		await fireEvent.change(screen.getByRole('combobox', { name: 'Related study' }), { target: { value: '1' } });
		expect(await screen.findByText('Same conclusion · Shared inputs')).toBeVisible();
		expect(screen.queryByText(other.summary)).toBeNull();
		await fireEvent(window, new Event('focus'));
		expect(await screen.findByRole('alert')).toHaveTextContent(/Operator access/);
		expect(screen.queryByText(comparison.explanation)).toBeNull();
		expect(screen.queryByText(item.summary)).toBeNull();
		expect(screen.queryByText('private source')).toBeNull();
		expect(request.mock.calls).toEqual([[detailPath + cutoff], [detailPath + '/comparison' + cutoff],
			[detailPath + '/comparison' + cutoff]]);
	});

	it('renders a single eligible study without implying agreement and rechecks the source on close', async () => {
		request.mockResolvedValueOnce(item).mockResolvedValueOnce({
			anchor: item, study_count: 1, input_count: 1, conflict: false,
			coverage: [{ outcome: 'contradicted', studies: 1, reviewed: 1, flagged: 0 }],
			explanation: 'Only the selected study qualifies.', related: [],
		}).mockRejectedValueOnce(new ApiError(404, 'unavailable'));
		open(null, item.id);
		await click('Compare studies');
		expect(await screen.findByText('Only the selected study qualifies.')).toBeVisible();
		expect(screen.getByText('1 study in scope')).toBeVisible();
		expect(screen.queryByText('Conflicting results')).toBeNull();
		expect(screen.queryByRole('link', { name: 'View related result' })).toBeNull();
		await click('Close comparison');
		expect(await screen.findByRole('alert')).toHaveTextContent(/record is unavailable/);
		expect(screen.queryByText(item.summary)).toBeNull();
		expect(request.mock.calls).toEqual([[detailPath], [detailPath + '/comparison'], [detailPath]]);
	});

	it('rejects an invalid link date even during retry and ignores an old comparison after the cutoff changes', async () => {
		let finish!: (data: FindingComparison) => void;
		request.mockResolvedValueOnce(item).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockRejectedValueOnce(new ApiError(404, 'withdrawn'));
		const view = open(null, item.id, '2026-02-29');
		expect(await screen.findByRole('alert')).toHaveTextContent(/invalid saved-through date/);
		expect(screen.getByRole('link', { name: 'All discoveries' })).toHaveAttribute('href', '/agents?tab=discoveries');
		await click('Retry read');
		expect(request).not.toHaveBeenCalled();
		await view.rerender({ missionId: null, findingId: item.id, savedThrough: '2026-03-01' });
		await click('Compare studies');
		await screen.findByText(/Comparing saved studies/);
		await view.rerender({ missionId: null, findingId: item.id, savedThrough: '2026-02-28' });
		expect(await screen.findByRole('alert')).toHaveTextContent(/record is unavailable/);
		expect(request).toHaveBeenLastCalledWith(detailPath + cutoff);
		finish(comparison);
		await waitFor(() => expect(screen.queryByText(other.summary)).toBeNull());
		expect(screen.queryByText(item.summary)).toBeNull();
	});

	it('retains the cutoff when retrying a denied filtered read or saving a preview', async () => {
		request.mockRejectedValueOnce(new ApiError(403, 'private')).mockResolvedValueOnce(page)
			.mockResolvedValueOnce(preview).mockResolvedValueOnce({ saved: 1 }).mockResolvedValueOnce(page);
		open(null, null, '2026-02-28');
		await click('Retry read');
		expect(await screen.findByLabelText('Saved through (UTC)')).toHaveValue('2026-02-28');
		await click('Check for new results');
		await click('Save this page');
		await screen.findByText('Saved 1 result to history.');
		expect(screen.getByLabelText('Saved through (UTC)')).toHaveValue('2026-02-28');
		const scoped = path + '?limit=10&' + cutoff.slice(1);
		expect(request.mock.calls.map(([url]) => url)).toEqual([scoped, scoped, path + '/preview?limit=10', path + '/import', scoped]);
	});

	it('keeps rebuilding separate from all history reads and comparisons', async () => {
		await rebuildFindingIndex();
		expect(request.mock.calls).toEqual([[path + '/rebuild', { method: 'POST', body: '{}' }]]);
	});

	it.each([
		[409, /source changed during comparison/],
		[408, /across missions timed out/],
	] as const)('rechecks only the selected study on retry after comparison status %i', async (status, expected) => {
		request.mockResolvedValueOnce(item).mockRejectedValueOnce(new ApiError(status, 'private')).mockResolvedValueOnce(item);
		open(null, item.id);
		await click('Compare studies');
		expect(await screen.findByRole('alert')).toHaveTextContent(expected);
		expect(screen.queryByText(item.summary)).toBeNull();
		await click('Retry read');
		expect(await screen.findByRole('button', { name: 'Compare studies' })).toBeVisible();
		expect(request.mock.calls).toEqual([[detailPath], [detailPath + '/comparison'], [detailPath]]);
	});
});

describe('correction flags', () => {
	const detail = path + '/' + item.id;
	const flagged: ResearchFinding = { ...item, correction_reason: 'measurement' };
	async function flag() {
		expect(await screen.findByRole('button', { name: 'Flag for correction' })).toBeDisabled();
		await fireEvent.change(screen.getByRole('combobox', { name: 'Correction reason' }), { target: { value: 'measurement' } });
		await click('Flag for correction');
	}

	it('records only the chosen reason for this version, then displays a reverified flag and no repeat action', async () => {
		let finish!: (result: { reason: string }) => void;
		request.mockResolvedValueOnce(item).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockResolvedValueOnce(flagged);
		const view = open(null, item.id);
		await flag();
		await screen.findByText(/Recording the correction flag/);
		await view.component.refresh();
		window.dispatchEvent(new Event('focus'));
		expect(request).toHaveBeenCalledTimes(2);
		expect(screen.queryByText(item.summary)).toBeNull();
		finish({ reason: 'measurement' });
		expect(await screen.findByText('Flagged for correction · Measurement')).toBeVisible();
		expect(screen.getByRole('status')).toHaveTextContent('Correction flag recorded for this version.');
		expect(screen.getByText(item.summary)).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Flag for correction' })).toBeNull();
		expect(request.mock.calls).toEqual([[detail], [detail + '/correction', {
			method: 'POST', body: JSON.stringify({ reason: 'measurement' }),
		}], [detail]]);
	});

	it.each([
		[new ApiError(409, 'private'), /already has a correction flag/],
		[new ApiOutcomeUnknownError('POST', detail + '/correction'), /Correction unconfirmed/],
		[new ApiError(403, 'private'), /Operator access/],
	] as const)('clears old detail and only retries the read after %s', async (error, expected) => {
		request.mockResolvedValueOnce(item).mockRejectedValueOnce(error).mockResolvedValueOnce(flagged);
		open(null, item.id);
		await flag();
		expect(await screen.findByRole('alert')).toHaveTextContent(expected);
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(screen.queryByText('private')).toBeNull();
		await click('Retry read');
		await screen.findByText('Flagged for correction · Measurement');
		expect(writes()).toHaveLength(1);
	});

	it('withholds success on a mismatched readback', async () => {
		request.mockResolvedValueOnce(item).mockResolvedValueOnce({ reason: 'measurement' }).mockResolvedValueOnce(item);
		open(null, item.id);
		await flag();
		expect(await screen.findByRole('alert')).toHaveTextContent(/Correction unconfirmed/);
		expect(screen.queryByText(item.claim)).toBeNull();
		expect(writes()).toHaveLength(1);
	});
});
