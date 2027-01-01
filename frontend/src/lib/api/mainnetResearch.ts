import { fetchApi } from './core';
import type { PaperAlternatives } from './researchPolicy';

export interface MainnetStudy {
	key: string;
	title: string;
	control: string;
	test: string;
	started_at: string;
	due_at: string;
	evidence_digest: string;
	state: 'waiting' | 'persisted' | 'not_repeated' | 'unresolved';
	evidence: string;
	conclusion: string;
	options: PaperAlternatives['options'];
}

export interface MainnetResearchReport {
	start: string;
	end: string;
	live_verified: number | null;
	live_unverified: number | null;
	paper_members: number | null;
	study?: MainnetStudy | null;
	findings: Array<{
		key: string;
		title: string;
		evidence: string;
		action: string;
		repeated: boolean;
	}>;
}

export interface MainnetResearchStatus {
	enabled: boolean;
	active: boolean;
	/** Older observation-only hosts omit this field. */
	investigating?: boolean;
	pending: boolean;
	version: number;
	start_context: string | null;
	automation_context?: string | null;
	automation?: {
		enabled: boolean;
		state: string;
		detail: string;
		task_id: number | null;
		model: string;
		tokens: number | null;
		estimated_microusd: number | null;
		expires_at: string | null;
		next_check: string | null;
	} | null;
	expires_at: string | null;
	hold: string | null;
	last_check: string | null;
	next_check: string | null;
	report: MainnetResearchReport | null;
	previous: MainnetResearchReport | null;
}

export type MainnetResearchChange =
	| { action: 'start' | 'investigate' | 'automate'; expected_version: number; start_context: string }
	| { action: 'stop' | 'check' | 'disarm'; expected_version: number; start_context?: never };

const path = '/research/mainnet';

export function getMainnetResearch(): Promise<MainnetResearchStatus> {
	return fetchApi(path, { cache: 'no-store' });
}

export function updateMainnetResearch(change: MainnetResearchChange): Promise<MainnetResearchStatus> {
	return fetchApi(path, {
		method: 'POST',
		body: JSON.stringify(change),
	});
}
