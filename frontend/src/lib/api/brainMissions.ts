import { fetchApi, LONG_TIMEOUT_MS } from './core';

export type BrainMissionState =
	| 'active'
	| 'completed'
	| 'contradicted'
	| 'inconclusive'
	| 'blocked'
	| 'cancelled';

export interface BrainResearchMission {
	id: string;
	title: string;
	category: string;
	objective: string;
	hypothesis: string;
	disproof: string;
	target_symbol: string | null;
	target_timeframe: string | null;
	assigned_agent: string;
	task_id: number | null;
	task_status: string | null;
	brain_decision_id: number | null;
	origin: 'brain' | 'operator';
	state: BrainMissionState;
	conclusion: string | null;
	created_at: string;
	updated_at: string;
	closed_at: string | null;
}

export interface BrainMissionsResponse {
	missions: BrainResearchMission[];
	active_count: number;
	max_concurrent: number;
	daily_used: number;
	max_daily: number | null;
}

export interface BrainMemoryItem {
	mission_id: string;
	title: string;
	category: string;
	target_symbol: string | null;
	target_timeframe: string | null;
	hypothesis: string;
	disproof: string;
	verdict: 'completed' | 'contradicted' | 'inconclusive' | 'blocked';
	conclusion: string;
	skeptic_status: 'pending' | 'running' | 'retrying' | 'failed' | 'reviewed' | 'concern' | 'not_applicable';
	skeptic_notes: string | null;
	skeptic_model: string | null;
	data_gap_ids?: string[];
	revisit?: {
		continued_task_id?: number;
		source?: string;
		required_through?: string | null;
		waiting?: string | null;
		stopped?: string | null;
		previous_id?: string;
		child_id?: string;
		task_id?: number;
	} | null;
	brain_feedback?: {
		status: string;
		decision_id: number | null;
		previous_id: number | null;
		waiting?: string | null;
		stopped?: boolean;
		evidence?: {
			id: string;
			task_id: number;
			display_id?: string | null;
			assigned_agent: string;
			state: BrainMissionState;
			status: string | null;
			skeptic_status: string | null;
			decision_id?: number;
		}[];
		answer: {
			mission_id: string;
			quote: string;
			disposition: 'limited_use' | 'defer' | 'exclude';
			reason: string;
			effect: string;
			next_step: string;
			evidence_source?: string;
		} | null;
	} | null;
	task_id: number | null;
	recorded_at: string;
	updated_at: string;
}

export interface BrainMemoryResponse {
	items: BrainMemoryItem[];
	total: number;
	pending_skeptic: number;
}

export function getBrainMissions(state?: BrainMissionState, limit = 24): Promise<BrainMissionsResponse> {
	const params = new URLSearchParams({ limit: String(limit) });
	if (state) params.set('state', state);
	return fetchApi(`/research/brain-missions?${params.toString()}`, { cache: 'no-store' });
}

export function cancelBrainMission(missionId: string): Promise<{ mission: BrainResearchMission }> {
	return fetchApi(`/research/brain-missions/${encodeURIComponent(missionId)}/cancel`, {
		method: 'POST',
	});
}

export function getBrainMemory(q = '', limit = 20): Promise<BrainMemoryResponse> {
	const params = new URLSearchParams({ limit: String(limit) });
	if (q.trim()) params.set('q', q.trim());
	return fetchApi(`/research/brain-memory?${params.toString()}`, { cache: 'no-store' });
}

export function challengeBrainMission(missionId: string): Promise<{ memory: BrainMemoryItem }> {
	return fetchApi(`/research/brain-missions/${encodeURIComponent(missionId)}/challenge`, {
		timeoutMs: LONG_TIMEOUT_MS,
		method: 'POST',
	});
}

export interface BrainGap {
	field_checks?: Array<{ fields: string[]; source?: string; reason?: string; first?: string; end?: string; window?: string }>;
	kind?: string;
	group_id?: string;
	group_label?: string;
	members?: number;
	open_members?: number;
	plan?: { reason: string; sources: string[] } | null;
	plan_model?: string | null;
	plan_task_id?: number | null;
	id: string;
	title: string;
	status: string;
	missing_dataset: string;
	missing_fields: string[];
	reason: string | null;
	source: string | null;
	updated_at: string;
	missions: string[];
	task_id: number | null;
	job_id: string | null;
	decision_id: number | null;
	stopped: boolean;
}

export interface GapPage {
	group_total?: number;
	report_total?: number;
	items: BrainGap[];
	total: number;
	counts: Record<string, number>;
}

export function getBrainGaps(status: string, q: string, offset: number, kind = '', group = ''): Promise<GapPage> {
	const params = new URLSearchParams({ status, q, offset: String(offset), limit: '20', kind, group, grouped: String(!group && !q) });
	return fetchApi(`/research/brain-gaps?${params}`, { cache: 'no-store' });
}

export function supplyGapSource(item: BrainGap, source: string): Promise<{ status: string }> {
	return fetchApi(`/research/brain-gaps/${encodeURIComponent(item.id)}/source`, {
		method: 'POST',
		body: JSON.stringify({ source, version: item.updated_at }),
	});
}
