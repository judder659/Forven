import { fetchApi } from './core';

/** Pointers into the operator's profile. No legacy prose, outcomes or scores. */
export interface HistoricalReference {
	id: string;
	kind: 'hypothesis' | 'memo' | 'artifact' | 'backtest';
	hypothesis: string | null;
	artifact: string | null;
	strategy: string | null;
	issue: 'source_time' | 'registration_time' | 'registration_link' | null;
	trusted: false;
}

export interface HistoricalPage {
	items: HistoricalReference[];
	next_cursor: string | null;
}

export interface HistoricalPreview extends HistoricalPage {
	preview_digest: string;
}

export interface HistoricalScope {
	limit?: number;
	cursor?: string;
	as_of?: string;
}

const path = '/research/history';

function scope({ limit = 10, cursor, as_of }: HistoricalScope) {
	return { limit, cursor, as_of };
}

function query(params: HistoricalScope) {
	const { limit, cursor, as_of } = scope(params);
	const values = new URLSearchParams({ limit: String(limit) });
	if (cursor !== undefined) values.set('cursor', cursor);
	if (as_of !== undefined) values.set('as_of', as_of);
	return values;
}

export function listHistoricalResearch(params: HistoricalScope = {}): Promise<HistoricalPage> {
	return fetchApi(path + '?' + query(params));
}

export function previewHistoricalResearch(params: HistoricalScope = {}): Promise<HistoricalPreview> {
	return fetchApi(path + '/preview?' + query(params));
}

export function importHistoricalResearch(params: HistoricalScope, digest: string): Promise<{ saved: number }> {
	return fetchApi(path + '/import', {
		method: 'POST', body: JSON.stringify({ ...scope(params), preview_digest: digest }),
	});
}
