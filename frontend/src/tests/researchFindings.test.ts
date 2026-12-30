import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
import {
	getResearchFinding, importResearchFindings, listResearchFindings, previewResearchFindings,
	type FindingPage, type FindingPreview, type ResearchFinding,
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
const open = (missionId: string | null = null, findingId: string | null = null) =>
	render(DiscoveriesView, { missionId, findingId });
const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
const writes = () => request.mock.calls.filter(([, init]) => init?.method === 'POST');

beforeEach(() => { request.mockReset().mockResolvedValue(page); });
afterEach(cleanup);

describe('private research history', () => {
	it('keeps malformed links out of the API and never imports a search instead of the previewed page', async () => {
		for (const id of ['', 'preview', 'import', '..', 'x/y', 'a'.repeat(65)]) {
			expect(() => getResearchFinding(id)).toThrow();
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
