import type { MissionExperiment } from '$lib/api/researchMissions';
import type {
	ResolutionAction, ReviewAction, ReviewRecord, ReviewRequest, ReviewResponse,
} from '$lib/api/researchReviews';
import type { ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
import { count, label, money } from './display';

export type ReviewEdit = ReviewAction | { objectionId: string };
export type Decision = { before: ReviewRecord } & (
	| { path: 'review'; id: string; body: ReviewRequest }
	| { path: 'response'; id: string; body: ReviewResponse }
);

export const actionNames: Record<ResolutionAction, string> = {
	ask_author: 'Ask Simulation Agent',
	respond: 'Respond', resolved: 'Mark resolved', refuted: 'Refute', accepted_risk: 'Accept residual risk', escalated: 'Escalate',
};

export const reviewButtons: Record<ReviewAction, string> = {
	request: 'Request review', cancel: 'Cancel review', reconcile: 'Settle saved review receipt',
};

export function recovery(action: ReviewAction | ResolutionAction) {
	return action === 'cancel' || action === 'reconcile';
}

export function objectionFor(record: ReviewRecord, edit: ReviewEdit) {
	return typeof edit === 'object' ? record.review?.objections.find(item => item.id === edit.objectionId) : undefined;
}

export function permitted(record: ReviewRecord, edit: ReviewEdit, enabled: boolean): boolean {
	if (!record.packet_digest) return false;
	if (typeof edit === 'string' && recovery(edit)) return record.allowed_actions.includes(edit);
	if (!enabled || record.mode !== 'observation' || record.state === 'stale') return false;
	if (edit === 'request') return record.allowed_actions.includes(edit) && record.terms.max_cost_microusd === 0;
	return !!objectionFor(record, edit)?.allowed_actions.length;
}

export function matches(record: ReviewRecord, experiment: MissionExperiment) {
	return record.experiment_id === experiment.id && record.revision === experiment.revision &&
		record.plan_digest === experiment.plan_digest && typeof record.packet_digest === 'string' &&
		Number.isSafeInteger(record.version) && record.version >= 1 && record.mode === 'observation';
}

function sameTerms(previous: ReviewRecord, next: ReviewRecord) {
	const before = previous.terms;
	const after = next.terms;
	return before.provider === after.provider && before.model === after.model &&
		before.max_tokens === after.max_tokens && before.max_cost_microusd === after.max_cost_microusd &&
		before.timeout_seconds === after.timeout_seconds;
}

/** Action availability or the evidence set can change without a new event. */
export function sameDecision(previous: ReviewRecord, next: ReviewRecord, edit: ReviewEdit) {
	if (previous.version !== next.version || previous.packet_digest !== next.packet_digest ||
		previous.review?.id !== next.review?.id || !sameTerms(previous, next)) return false;
	if (typeof edit === 'string') return next.allowed_actions.includes(edit);
	const oldItem = objectionFor(previous, edit);
	const newItem = objectionFor(next, edit);
	return !!oldItem && !!newItem && oldItem.claim === newItem.claim &&
		oldItem.allowed_actions.join() === newItem.allowed_actions.join() &&
		oldItem.evidence_ids.join() === newItem.evidence_ids.join() &&
		previous.evidence_ids.join() === next.evidence_ids.join();
}

function sameEvidence(expected: string[], actual: string[]) {
	return expected.length === actual.length && expected.every((id, index) => actual[index] === id);
}

/** A replay returns the original result, even when the open tab has since observed a newer one. */
export function matchesReceipt(next: ReviewRecord, decision: Decision) {
	const { before, body } = decision;
	const review = next.review;
	if (!review?.id || !review.mission_id || before.version !== body.expected_version ||
		next.version <= body.expected_version || next.packet_digest !== before.packet_digest ||
		!sameTerms(before, next) || !sameEvidence(before.evidence_ids, next.evidence_ids)) return false;
	if (decision.path === 'review' && decision.body.action === 'request') {
		return decision.id === next.experiment_id && review.id !== before.review?.id &&
			review.mission_id !== before.review?.mission_id && next.allowed_actions.includes('cancel') &&
			['queued', 'blocked', 'stale'].includes(next.state);
	}
	if (!before.review || review.id !== before.review.id || review.mission_id !== before.review.mission_id) return false;
	if (decision.path === 'review') {
		const { action } = decision.body;
		return decision.id === next.experiment_id && !next.allowed_actions.includes(action) &&
			(next.state === 'blocked' || next.state === 'stale' || (action === 'reconcile' && next.state === 'reviewed'));
	}
	const response = decision.body;
	const original = before.review.objections.find(item => item.id === response.objection_id);
	const item = review.objections.find(item => item.id === response.objection_id);
	if (decision.id !== review.id || !original || !item || item.responses.length !== original.responses.length + 1 ||
		!sameEvidence(original.evidence_ids, item.evidence_ids)) return false;
	const reply = item.responses[item.responses.length - 1];
	if (response.action === 'ask_author') {
		return reply.actor === 'simulation-agent' && reply.action === 'respond' && !!reply.reason.trim() &&
			sameEvidence(original.evidence_ids, reply.evidence_ids);
	}
	return reply.actor === 'operator' && reply.action === response.action && reply.reason === response.reason &&
		sameEvidence(response.evidence_ids, reply.evidence_ids);
}

export function evidenceLabel(experiment: MissionExperiment, id: string) {
	const index = experiment.evidence.findIndex(item => item.id === id);
	if (index < 0) return 'Unavailable evidence';
	const { scenario, leg, kind } = experiment.evidence[index];
	return [`Evidence ${index + 1}`, scenario ? label(scenario) : label(kind), leg ? label(leg) : ''].filter(Boolean).join(' · ');
}

export function decisionReview(record: ReviewRecord, decision: Decision, run: ConfirmSpec['run']): ConfirmSpec {
	const { body } = decision;
	const rows: ConfirmSpec['rows'] = [
		['Experiment', record.experiment_id], ['Revision', String(record.revision)],
		['Review version', String(body.expected_version)], ['Reason', body.reason],
	];
	if (decision.path === 'response') {
		const response = decision.body;
		const objection = record.review?.objections.find(item => item.id === response.objection_id);
		rows.push(['Review', decision.id], ['Objection ID', response.objection_id], ['Claim', objection?.claim ?? 'Unavailable'],
			['Decision', actionNames[response.action]], ['Citations', response.evidence_ids.join(' · ')]);
		if (response.action === 'ask_author') {
			return {
				title: 'Ask the original Simulation Agent?', cta: actionNames.ask_author, rows, run,
				warn: 'A fixed evidence readback uses the single reply. Your reason stays in the audit. No model call, spending or new experiment follows.',
			};
		}
		return {
			title: 'Record this response?', cta: 'Record response', rows, run,
			warn: 'This adds a permanent response. No rerun, approval or setting change follows. Required checks still apply.',
		};
	}
	const { action } = decision.body;
	if (action === 'reconcile' && record.review) {
		const { id, usage } = record.review;
		rows.push(['Review', id], ['Pending tokens', count(usage.pending_tokens)], ['Pending cost', money(usage.pending_microusd)]);
	}
	rows.push(['Provider', record.terms.provider], ['Model', record.terms.model],
		['Token limit', count(decision.body.max_tokens)], ['Cost limit', money(decision.body.max_cost_microusd)],
		['Time limit', record.terms.timeout_seconds + ' seconds'], ['Evidence digest', decision.body.packet_digest]);
	if (action === 'reconcile') {
		return {
			title: 'Settle the saved review receipt?', cta: reviewButtons.reconcile, rows, run,
			warn: 'Apply the saved receipt to the existing reservation. This may finalize the saved critique if the review is still authorized. No new request or charge follows.',
		};
	}
	return {
		title: action === 'cancel' ? 'Cancel this review?' : 'Request a simulated review?',
		cta: reviewButtons[action], rows, run, danger: action === 'cancel',
		warn: action === 'cancel'
			? 'Pending usage can still settle. The original results stay available.'
			: 'A separate free simulation checks the frozen evidence. This cannot approve a recommendation or change your profile.',
	};
}
