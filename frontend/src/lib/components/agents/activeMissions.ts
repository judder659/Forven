import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
import type { ResearchMission } from '$lib/api/researchMissions';
import { parseUtc, shortDate } from '$lib/utils/forge/time';
import { label, signed, subjectLabel } from './missions/display';

const icons = {
	btc: 'M7 5h7c6 0 6 7 0 7H9m5 0c7 0 7 7 0 7H7M9 5v14M11 3v2m3-2v2M11 19v2m3-2v2',
	overlap: 'M14 12a6 6 0 1 1-12 0 6 6 0 1 1 12 0ZM22 12a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z',
	receipt: 'M5 2l3 2 4-2 4 2 3-2v20l-3-2-4 2-4-2-3 2ZM9 9h6m-6 4h6m-6 4h3',
	settings: 'M4 6h8m4 0h4M4 12h2m4 0h10M4 18h10m4 0h2M12 4v4M8 10v4m8 2v4',
	study: 'M9 3h6m-5 0v7l-6 9q-.8 2 2 2h12q2.8 0 2-2l-6-9V3M7.5 14.5Q10 13 12 14.5t4.5 0'
};

export interface MissionRow {
	kind: 'mission' | 'study' | 'discovery';
	id: string;
	title: string;
	subtitle: string;
	icon: string;
	color: string;
	stage: string;
	note: string;
	progress?: { done: number; total: number; unit: string };
}

export function missionRow(m: ResearchMission): MissionRow {
	const portfolio = m.subject === 'portfolio';
	const setting = m.subject === 'setting';
	const btc = !portfolio && !setting && m.market?.startsWith('BTC/');
	const latest = m.experiments.at(-1);
	const runs = latest?.runs;
	const done = runs?.filter(run => run.status === 'measured').length ?? 0;
	const result = latest?.report;
	const attempt = m.attempts.at(-1);
	const stage = m.state !== 'active' ? label(m.state)
		: m.deadline_elapsed ? 'Deadline passed'
		: m.pending_stops ? 'Stopping'
		: portfolio ? 'Observing'
		: runs?.some(run => run.status === 'unconfirmed') ? 'Unconfirmed'
		: runs?.some(run => run.status === 'in_progress') ? (setting ? 'Replaying' : 'Backtesting')
		: attempt?.status === 'queued' ? 'Queued'
		: attempt?.status === 'running' ? 'Running' : 'Active';
	const progress = runs?.length ? { done, total: runs.length, unit: 'comparisons measured' } : undefined;
	const note = result?.subject === 'setting' ? 'Simulated replay'
		: result && result.difference_pp != null ? signed(result.difference_pp, ' pp') + ' vs. control'
		: progress ? done + ' of ' + progress.total + ' measured'
		: 'Updated ' + shortDate(m.updated_at);
	return {
		kind: 'mission', id: m.id, title: m.objective,
		subtitle: [m.market, m.timeframe, subjectLabel(m)].filter(Boolean).join(' · '),
		icon: portfolio ? icons.overlap : setting ? icons.settings : btc ? icons.btc : icons.study,
		color: portfolio ? '#ba9aff' : setting ? '#59dfc2' : btc ? '#ffb563' : '#69c8ff',
		stage, note, progress,
	};
}

// A mainnet study has seven complete UTC days after selection. This track
// measures elapsed time only. Evidence is supplied separately by the worker.
function elapsedWeek(dueAt: string, now: number): MissionRow['progress'] {
	const due = parseUtc(dueAt);
	if (!due) return;
	const done = Math.max(0, Math.min(7, 7 - Math.ceil((due - now) / 86_400_000)));
	return { done, total: 7, unit: 'UTC days elapsed' };
}

export function mainnetRows(status: MainnetResearchStatus | null, now: number): MissionRow[] {
	if (!status?.enabled || !status.active) return [];
	const { report, automation, hold } = status;
	const study = status.investigating ? report?.study : null;
	const paper = study?.key.startsWith('paper:');
	const waiting = study?.state === 'waiting';
	const progress = waiting && !hold ? elapsedWeek(study.due_at, now) : undefined;
	const verified = report?.live_verified;
	const unverified = report?.live_unverified;
	const receiptCount = study?.key === 'live:receipts' && verified != null && unverified != null && verified + unverified > 0
		? verified + ' of ' + (verified + unverified) + ' verified' : '';
	const rows: MissionRow[] = [{
		kind: 'study', id: 'study', title: study?.title ?? (status.investigating ? 'Mainnet investigation' : 'Daily research checks'),
		subtitle: paper ? 'Paper portfolio · Observation' : 'Mainnet · Read only',
		icon: paper ? icons.overlap : icons.receipt, color: paper ? '#ba9aff' : '#69c8ff',
		stage: hold ? 'On hold' : status.pending ? 'Check pending' : progress?.done === 7 ? 'Review due'
			: waiting ? 'Observing' : study ? 'Study complete' : 'Monitoring',
		note: receiptCount ? receiptCount : progress ? progress.done + ' of 7 days elapsed' : study ? label(study.state)
			: status.next_check ? 'Next check ' + shortDate(status.next_check) : '',
		progress,
	}];
	if (automation?.enabled) rows.push({
		kind: 'discovery', id: 'discovery', title: 'Strategy discovery',
		subtitle: 'BTC/USDT · 4h · Local data', icon: icons.btc, color: '#ffb563',
		stage: hold ? 'On hold' : label(automation.state),
		note: automation.task_id != null ? 'Developer task ' + automation.task_id
			: automation.next_check ? 'Next check ' + shortDate(automation.next_check) : '',
	});
	return rows;
}
