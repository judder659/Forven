import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import {
	importHistoricalResearch, listHistoricalResearch, previewHistoricalResearch, type HistoricalReference,
} from '$lib/api/researchHistory';
import HistoricalImport from '$lib/components/agents/discoveries/HistoricalImport.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: request,
}));

const path = '/research/history';
const row: HistoricalReference = {
	id: '1'.repeat(64), kind: 'backtest', strategy: 'S00001', hypothesis: 'H00001',
	artifact: null, issue: 'registration_link', trusted: false,
};
const page = { items: [row], next_cursor: row.id, preview_digest: 'a'.repeat(64) };
const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));

beforeEach(() => { request.mockReset(); });
afterEach(cleanup);

describe('historical research import', () => {
	it('keeps the page scope on reads and sends only the exact confirmation fields', async () => {
		const scope = { limit: 5, cursor: row.id, as_of: '2025-03-01T12:00:00Z', trusted: true, notes: 'private' };
		await listHistoricalResearch(scope);
		await previewHistoricalResearch(scope);
		await importHistoricalResearch(scope, page.preview_digest);
		const query = '?limit=5&cursor=' + row.id + '&as_of=2025-03-01T12%3A00%3A00Z';
		expect(request.mock.calls).toEqual([
			[path + query], [path + '/preview' + query],
			[path + '/import', { method: 'POST', body: JSON.stringify({
				limit: 5, cursor: row.id, as_of: scope.as_of, preview_digest: page.preview_digest,
			}) }],
		]);
	});

	it('saves only an explicit preview and supports resuming a page with a UTC cutoff', async () => {
		request.mockResolvedValueOnce({ ...page, notes: 'private' }).mockResolvedValueOnce({ saved: 1 })
			.mockResolvedValueOnce({ ...page, items: [], next_cursor: null }).mockResolvedValueOnce(page);
		render(HistoricalImport, { through: '2025-03-01' });
		await click('Historical references');
		expect(request).not.toHaveBeenCalled();
		await click('Preview historical references');
		expect(await screen.findByText(/Unresolved link/)).toBeVisible();
		expect(screen.getByText('H00001 · S00001')).toBeVisible();
		expect(screen.queryByText(/private$/)).toBeNull();
		expect(request).toHaveBeenCalledTimes(1);
		await click('Save references');
		expect(await screen.findByText('Saved 1 historical reference.')).toBeVisible();
		expect(screen.queryByText(/Unresolved link/)).toBeNull();
		await click('Next references');
		expect(await screen.findByText('No new references to save.')).toBeVisible();
		await click('Saved references');
		expect(await screen.findByText('Previously saved references')).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Save references' })).toBeNull();
		const cutoff = '&as_of=2025-03-01T23%3A59%3A59.999999Z';
		expect(request.mock.calls).toEqual([
			[path + '/preview?limit=10' + cutoff],
			[path + '/import', { method: 'POST', body: JSON.stringify({
				limit: 10, as_of: '2025-03-01T23:59:59.999999Z', preview_digest: page.preview_digest,
			}) }],
			[path + '/preview?limit=10&cursor=' + row.id + cutoff],
			[path + '?limit=10' + cutoff],
		]);
	});

	it.each([
		[new ApiError(409, 'private details'), /References changed/],
		[new ApiError(403, 'private details'), /Check operator access/],
		[new Error('private details'), /Save unconfirmed/],
	])('discards stale previews and never retries an unconfirmed save automatically', async (error, expected) => {
		request.mockResolvedValueOnce(page).mockRejectedValueOnce(error);
		render(HistoricalImport);
		await click('Historical references');
		await click('Preview historical references');
		await click('Save references');
		expect(await screen.findByRole('alert')).toHaveTextContent(expected);
		expect(screen.queryByText(/Unresolved link|private details/)).toBeNull();
		expect(screen.queryByRole('button', { name: 'Next references' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Save references' })).toBeNull();
		expect(request).toHaveBeenCalledTimes(2);
	});

	it('ignores an in-flight response when the disclosure closes', async () => {
		let deliver!: (value: typeof page) => void;
		request.mockReturnValueOnce(new Promise(resolve => { deliver = resolve; }));
		render(HistoricalImport);
		await click('Historical references');
		await click('Preview historical references');
		await click('Historical references');
		deliver(page);
		await click('Historical references');
		expect(screen.queryByText(/Unresolved link/)).toBeNull();
		expect(screen.queryByRole('button', { name: 'Save references' })).toBeNull();
		expect(request).toHaveBeenCalledTimes(1);
	});
});
