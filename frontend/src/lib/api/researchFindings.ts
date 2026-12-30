import { fetchApi } from './core';
import { resourceId, type MissionSource, type MissionSubject } from './researchMissions';

export type ComparisonOutcome = 'supported_in_scope' | 'contradicted' | 'inconclusive';

/** Operator history only. A closed comparison cannot certify itself. */
export interface ResearchFinding {
	id: string;
	version: number;
	previous_id: string | null;
	mission_id: string;
	experiment_id: string;
	revision: number;
	subject: MissionSubject;
	source: MissionSource;
	claim: string;
	control: string;
	conclusion: ComparisonOutcome;
	summary: string;
	scope: string;
	limitations: string[];
	evidence_ids: string[];
	review_id: string | null;
	review_version: number;
	review_state: string;
	holds: string[];
	measured_at: string;
	trusted: false;
}

export interface FindingPage {
	enabled: boolean;
	disabled_reason: string | null;
	publication_hold: string;
	items: ResearchFinding[];
	next_cursor: string | null;
}

export interface FindingPreview {
	items: ResearchFinding[];
	next_cursor: string | null;
	unchanged: number;
	unavailable: number;
	preview_digest: string;
}

export interface FindingScope {
	mission_id?: string;
	cursor?: string;
	limit?: number;
}

export interface FindingSearch extends FindingScope {
	subject?: MissionSubject;
	conclusion?: ComparisonOutcome;
	q?: string;
	as_of?: string;
}

const path = '/research/findings';

// Search terms only apply to saved history. Preview and save carry exactly
// the same page scope, even if a search field changes before confirmation.
function pageScope({ mission_id, cursor, limit = 10 }: FindingScope) {
	return { limit, ...(mission_id !== undefined && { mission_id: resourceId(mission_id) }), ...(cursor && { cursor }) };
}

function queryString(scope: FindingScope) {
	const { limit, mission_id, cursor } = pageScope(scope);
	const query = new URLSearchParams({ limit: String(limit) });
	if (mission_id) query.set('mission_id', mission_id);
	if (cursor) query.set('cursor', cursor);
	return query;
}

export function listResearchFindings(search: FindingSearch = {}): Promise<FindingPage> {
	const query = queryString(search);
	if (search.subject) query.set('subject', search.subject);
	if (search.conclusion) query.set('conclusion', search.conclusion);
	if (search.q?.trim()) query.set('q', search.q.trim());
	if (search.as_of) query.set('as_of', search.as_of);
	return fetchApi(`${path}?${query}`);
}

export function getResearchFinding(id: string): Promise<ResearchFinding> {
	if (!/^[a-f0-9]{64}$/.test(id)) throw new Error('Invalid history link.');
	return fetchApi(`${path}/${id}`);
}

export function previewResearchFindings(scope: FindingScope = {}): Promise<FindingPreview> {
	return fetchApi(`${path}/preview?${queryString(scope)}`);
}

export function importResearchFindings(scope: FindingScope, digest: string): Promise<{ saved: number }> {
	return fetchApi(`${path}/import`, {
		method: 'POST', body: JSON.stringify({ ...pageScope(scope), preview_digest: digest }),
	});
}
