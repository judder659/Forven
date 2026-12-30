import { fetchApi } from './core';
import { resourceId } from './researchMissions';

export interface StudyDiagnostic {
	code: string;
	status: 'pass' | 'defect' | 'concern' | 'unavailable' | 'not_applicable';
	message: string;
	required: boolean;
	value?: number | null;
	unit?: string | null;
	threshold?: number | null;
	evidence_ids: string[];
}

export type ReviewReplyAction = 'respond' | 'resolved' | 'refuted' | 'accepted_risk' | 'escalated';
export type ResolutionAction = ReviewReplyAction | 'ask_author';
export type ReviewAction = 'request' | 'cancel' | 'reconcile';

export interface ReviewObjection {
	id: string;
	code?: string;
	kind: 'defect' | 'concern' | 'open_question';
	severity: 'material' | 'minor';
	claim: string;
	rationale: string;
	suggested_check: string;
	evidence_ids: string[];
	allowed_actions: ResolutionAction[];
	responses: Array<{
		actor: string;
		action: ReviewReplyAction;
		reason: string;
		evidence_ids: string[];
		created_at: string;
	}>;
}

export interface SkepticReview {
	id: string;
	mission_id: string;
	reviewer: string;
	route: string;
	independence: string;
	created_at: string;
	completed_at: string | null;
	summary: string | null;
	usage: { tokens: number; cost_microusd: number; pending_tokens: number; pending_microusd: number };
	objections: ReviewObjection[];
}

export interface ReviewRecord {
	experiment_id: string;
	revision: number;
	plan_digest: string | null;
	version: number;
	packet_digest: string;
	state: 'unreviewed' | 'queued' | 'running' | 'blocked' | 'reviewed' | 'stale';
	mode: 'observation';
	allowed_actions: ReviewAction[];
	reason: string | null;
	diagnostics: StudyDiagnostic[];
	measured_context?: Array<{ code: string; message: string; evidence_ids: string[] }>;
	evidence_ids: string[];
	eligible: boolean;
	holds: string[];
	terms: { provider: string; model: string; max_tokens: number; max_cost_microusd: number; timeout_seconds: number };
	review: SkepticReview | null;
}

interface ReviewIntent {
	command_id: string;
	expected_version: number;
	reason: string;
}

export interface ReviewRequest extends ReviewIntent {
	action: ReviewAction;
	packet_digest: string;
	max_tokens: number;
	max_cost_microusd: number;
}

export interface ReviewResponse extends ReviewIntent {
	action: ResolutionAction;
	objection_id: string;
	evidence_ids: string[];
}

const reviewPath = (experimentId: string) => `/research/experiments/${resourceId(experimentId)}/reviews`;

export function getExperimentReview(experimentId: string): Promise<ReviewRecord> {
	return fetchApi(reviewPath(experimentId));
}

export interface ReviewEvents {
	experiment_id: string;
	version: number;
	next_cursor: string | null;
	items: Array<{
		review_id: string;
		sequence: string;
		actor: string;
		action: string;
		reason: string | null;
		created_at: string;
	}>;
}

export function getReviewEvents(experimentId: string, cursor?: string | null): Promise<ReviewEvents> {
	const search = cursor ? '?' + new URLSearchParams({ cursor }) : '';
	return fetchApi(reviewPath(experimentId) + '/events' + search);
}

export function requestExperimentReview(experimentId: string, command: ReviewRequest): Promise<ReviewRecord> {
	return fetchApi(reviewPath(experimentId), { method: 'POST', body: JSON.stringify(command) });
}

export function respondToReview(reviewId: string, command: ReviewResponse): Promise<ReviewRecord> {
	return fetchApi(`/research/reviews/${resourceId(reviewId)}/responses`, { method: 'POST', body: JSON.stringify(command) });
}
