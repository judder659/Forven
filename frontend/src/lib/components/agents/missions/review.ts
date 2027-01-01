import type { MissionAction, MissionCapability, MissionCommand, ResearchMission } from '$lib/api/researchMissions';
import type { ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
import { count, money, sourceLabel, timestamp } from './display';

export const buttons: Record<MissionAction, string> = {
	start: 'Start mission', pause: 'Pause', resume: 'Resume', cancel: 'Cancel mission',
	close: 'Close with report', edit: 'Edit draft', amend: 'Change limits', reconcile: 'Reconcile usage',
	handoff: 'Send for validation',
};

const warnings: Record<MissionAction, string> = {
	start: 'Queue this comparison using a free local test provider. The deadline continues during pauses.',
	pause: 'No new work can start. In-flight work stops at its next safe point. The deadline keeps running.',
	resume: 'The worker will recheck the plan, permissions and remaining limits before continuing.',
	cancel: 'This decision is final. Work already in progress may still settle.',
	close: 'This ends the mission and preserves the available report and evidence.',
	edit: 'Review the new draft. Saving it does not start any work.',
	amend: 'Changing the limits pauses active work. Review the new limits before resuming. Earlier charges remain recorded.',
	reconcile: 'Compare this reservation with trusted usage records. This cannot send a new request.',
	handoff: 'Start an independent validation workflow for this registered strategy. Validation may continue after the mission stops. All validation gates still apply.',
};

export function commandReview(
	mission: ResearchMission,
	capability: MissionCapability,
	request: MissionCommand,
	run: ConfirmSpec['run'],
): ConfirmSpec {
	const action = request.action;
	const revised = action === 'amend' && !!(request.objective || request.source);
	const limits = request.limits ?? mission.limits;
	const rows: ConfirmSpec['rows'] = [
		['Mission', mission.id], ['Version', String(request.expected_version)],
		['Question', request.objective ?? mission.objective],
	];
	if (mission.subject === 'portfolio') {
		rows.push(['Evidence', 'Same paper cohort and threshold, seven complete UTC days after start'],
			['Deadline', timestamp(limits.deadline)], ['Cost', 'No model calls or queued work']);
		if (request.reason) rows.push(['Reason', request.reason]);
		return {
			title: buttons[action] + '?', cta: buttons[action], rows, run, danger: action === 'cancel',
			warn: action === 'start' ? 'Freeze the next full week. Return after it ends to check the prediction.'
				: action === 'close' ? 'Record the result. Missing or incomparable evidence leaves the prediction unresolved.'
				: 'End the observation without evaluating the prediction.',
		};
	}
	if (mission.subject === 'setting') {
		rows.push(['Data', 'Simulated workloads in isolated copies'], ['Scope', 'No changes to your profile']);
		if (mission.study) rows.push(['Ideas in progress at once', `${mission.study.baseline} (control) → ${mission.study.variant} (trial)`]);
	} else {
		rows.push(['Data', `${sourceLabel(request.source ?? mission.source)} · ${mission.market} · ${mission.timeframe}`]);
	}
	if (mission.strategy_id) rows.push(['Strategy', mission.strategy_id]);
	if (action === 'start' || action === 'resume' || action === 'edit' || action === 'handoff' || revised) {
		if (mission.subject === 'setting' && capability.settings_study) {
			rows.push(['Claim', capability.settings_study.claim], ['Control', capability.settings_study.control]);
		} else {
			rows.push(['Claim', capability.claim], ['Control', capability.control],
				['Test', `Positive lift at normal costs in the later period, at least ${capability.minimum_trades} closes per leg`]);
		}
	}
	if (action === 'start' || action === 'resume' || request.limits) {
		rows.push(['Experiment limit', count(limits.max_experiments)], ['Token limit', count(limits.max_tokens)],
			['Model cost limit', money(limits.max_cost_microusd)], ['Deadline', timestamp(limits.deadline)]);
	}
	const latest = mission.experiments.at(-1);
	if (action === 'handoff' && latest?.report) rows.push(['Revision', String(latest.revision)], ['Result', latest.report.summary]);
	if (request.reservation_id) rows.push(['Reservation', request.reservation_id]);
	if (request.reason) rows.push(['Reason', request.reason]);
	return {
		title: revised ? 'Save a new comparison revision?' : buttons[action] + '?',
		cta: revised ? 'Save revision' : action === 'edit' ? 'Save draft' : action === 'amend' ? 'Save limits' : buttons[action],
		warn: revised ? 'This closes the previous comparison and preserves its evidence. A new revision needs a separate resume decision.' : warnings[action],
		rows, danger: action === 'cancel' || action === 'close', run,
	};
}
