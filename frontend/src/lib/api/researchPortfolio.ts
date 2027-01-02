import { fetchApi } from './core';

export interface PaperIssue {
	key: string;
	title: string;
	route: 'brain' | 'operator' | 'risk';
	eligible: boolean;
	evidence: string;
	alternative: string;
	test: string;
	falsifier: string;
	stop: string;
}

interface Scenario {
	remove: string[];
	add: string | null;
	net: number;
	delta: number;
	leave_one_day_out_delta: [number, number];
	shared_loss_days: number | null;
	max_drawdown: number;
	lost_coverage: string[];
	added_coverage: string[];
}

export type PaperReplay = { available: false; reason: string } | {
	available: true; assumptions: string; review: string; alternatives: string | null;
	rows: Scenario[]; standalone: Record<string, { net: number; drawdown_days: number }>;
	control?: string[]; admitted_at?: Record<string, string>;
};

export interface PaperObservation {
	id: string;
	start: string;
	end: string;
	metric_version: string;
	members: string[];
	summary: string;
	limitations: string[];
	issues: PaperIssue[];
	metrics: {
		coverage: Record<string, { market: string; half_days: number; trades: number; last_mark: string | null }>;
		exposure: { samples: number; markets?: Record<string, number>; sides?: Record<string, number>; reason?: string };
		regimes: { opportunities: Record<string, number>; entries: Record<string, number>; reason: string | null };
		pairs: Array<{ members: string[]; samples: number; days: number; correlation: number | null;
			same_side_overlap: number | null; shared_loss_days: number | null; common_drawdown_days: number | null; reason: string | null }>;
		scenarios: PaperReplay;
		admission_replay?: PaperReplay;
		expectations: Record<string, { reason: string } | {
			expected_net: number; observed_net: number; reference_trades: number; observed_trades: number;
		}>;
	};
}

export type Dismissal = 'already_investigating' | 'outside_scope' | 'insufficient_evidence';

export interface PaperProposal {
	id: string;
	version: number;
	state: 'open' | 'dismissed' | 'drafted';
	expires_at: string;
	reason: Dismissal | null;
	recheck_at: string | null;
	prior_mission_id?: string | null;
	prior_decision: { reason: Dismissal; recheck_at: string } | null;
	mission_id: string | null;
	stale: boolean;
	follow_up_id?: string | null;
	follow_up: 'persisted' | 'not_repeated' | 'unresolved' | null;
	evidence_digest: string | null;
	issue: (PaperIssue & {
		previous_evidence: string; prior_id: string; current_id: string; members: string[];
		start: string; end: string; control: string; prediction: string; contrary: string;
		cost_microusd: number; authority: string;
	}) | null;
}

export interface PaperPage {
	enabled: boolean;
	proposals_enabled: boolean;
	observation: PaperObservation | null;
	reason: string | null;
	items: PaperProposal[];
	next_cursor: string | null;
}

function checked(value: string, pattern: RegExp) {
	if (!pattern.test(value)) throw new Error('Invalid paper research reference.');
	return value;
}

const proposalId = /^[a-f0-9]{32}$/;
const digest = /^[a-f0-9]{64}$/;
const sequence = /^[1-9][0-9]{0,18}$/;

export function listPaperProposals(query: URLSearchParams): Promise<PaperPage> {
	const params = new URLSearchParams();
	if (query.has('proposal')) params.set('proposal_id', checked(query.get('proposal')!, proposalId));
	if (query.has('version')) params.set('version', checked(query.get('version')!, sequence));
	if (query.has('paperCursor')) params.set('cursor', checked(query.get('paperCursor')!, sequence));
	return fetchApi('/research/proposals' + (params.toString() ? '?' + params : ''));
}

export function getPaperObservation(id: string): Promise<PaperObservation> {
	return fetchApi('/research/observations/' + checked(id, digest));
}

export function observePaperPortfolio(includePrevious: boolean): Promise<{
	id: string; previous_id: string | null; previous_changed: boolean;
}> {
	return fetchApi('/research/observations', {
		method: 'POST', body: JSON.stringify({ include_previous: includePrevious }),
	});
}

export function decidePaperProposal(row: PaperProposal, reason?: Dismissal): Promise<{ state: 'drafted' | 'dismissed'; mission_id: string | null }> {
	if (row.stale || row.state !== 'open' || !row.evidence_digest || !row.issue) throw new Error('Refresh the proposal first.');
	return fetchApi('/research/proposals/' + checked(row.id, proposalId) + '/commands', {
		method: 'POST', body: JSON.stringify({
			expected_version: row.version, evidence_digest: checked(row.evidence_digest, digest),
			...(reason ? { action: 'dismiss', reason } : { action: 'draft' }),
		}),
	});
}
