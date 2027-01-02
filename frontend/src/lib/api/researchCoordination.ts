import { fetchApi } from './core';

export interface ShadowDecision {
	action: 'stop' | 'hold' | 'observe' | 'superseded';
	reason: string;
	spent_microusd: number | null;
	reserved_microusd: number | null;
	evidence_count: number | null;
	unresolved_count: number | null;
}

export interface ShadowQueue {
	mode: 'shadow';
	pending: number;
	leased: number;
	failed: number;
	delivered: number;
	has_more: boolean;
	clock?: {
		enabled: boolean;
		last_check: string | null;
		last_result: 'running' | 'checked' | 'failed' | null;
		next_check: string | null;
	};
	queue_check?: { first_at: string; last_at: string; state: 'waiting' | 'confirmed' | 'stale'; reason: string | null } | null;
	items: Array<{
		id: number;
		source: 'mission' | 'observation' | 'proposal' | 'signal';
		event?: string;
		version: number | null;
		mission_id: string | null;
		state: 'pending' | 'leased' | 'failed' | 'delivered';
		attempts: number;
		created_at: string | null;
		decision: ShadowDecision | null;
	}>;
}

const path = '/research/coordination';

export function getShadowQueue(): Promise<ShadowQueue> {
	return fetchApi(path);
}

export function checkShadowBatch(): Promise<ShadowQueue> {
	return fetchApi(path + '/replay', { method: 'POST' });
}
