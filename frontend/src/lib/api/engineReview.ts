import { fetchApi } from './core';
import type { ExecutionCandidate } from './executionCheck';

interface Item {
	strategy_id: string;
	previous_version: number;
	attempt?: string;
	result_id?: string;
	reason?: string;
}

export type ReplayMatch = Item & ExecutionCandidate & {
	status: 'matched';
	symbol: string;
	timeframe: string;
	previous_result_id: string;
	previous_created_at: string | null;
	warnings: string[];
};

export interface EngineReview {
	engine_version: number;
	network: string | null;
	review_id: string | null;
	hold: string | null;
	items: (ReplayMatch | (Item & { status: 'queued' | 'running' | 'held' }))[];
}

const path = '/live/netting/engine-review';
export function getEngineReview(): Promise<EngineReview> {
	return fetchApi(path);
}
export function approveEngineReview(review_id: string, confirm: string): Promise<{ approved: number }> {
	return fetchApi(`${path}/approve`, { method: 'POST', body: JSON.stringify({ review_id, confirm }) });
}
export function retryEngineReplay(strategy_id: string, attempt: string): Promise<{ queued: boolean }> {
	return fetchApi(`${path}/retry`, { method: 'POST', body: JSON.stringify({ strategy_id, attempt }) });
}
