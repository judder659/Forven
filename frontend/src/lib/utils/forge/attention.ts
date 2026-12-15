// "Needs you": the short list of things only the operator can move. Everything
// else in the factory resolves on its own (evidence accumulates, validation runs
// finish, sweeps archive failures), so it stays off this list on purpose.

import type { PipelineExplainBlocker, PipelineExplainStrategy } from '$lib/api/lifecycle';
import type { LiveFleet } from '$lib/api/dashboard';
import type { NowWorkingRow } from '$lib/api/forven';
import type { HealthStatusResponse } from '$lib/api/types';
import type { ManagerRow } from '$lib/utils/strategy';
import { approvalTypeLabel, cleanReason, stageLabel, type Tone } from './status';

export type AttentionKind = 'approval' | 'probation' | 'live' | 'blocked' | 'stalled' | 'recovery' | 'health';

export interface AttentionItem {
	key: string;
	kind: AttentionKind;
	tone: Tone;
	strategyId: string | null;
	/** Friendly name; several strategies can share one, so `meta` carries the id. */
	title: string;
	meta: string;
	detail: string;
	actionLabel: string;
	href: string;
}

const KIND_RANK: Record<AttentionKind, number> = {
	approval: 0,
	probation: 1,
	live: 2,
	health: 3,
	stalled: 4,
	recovery: 5,
	blocked: 6,
};

export function containerHref(id: string): string {
	return `/lab/strategy/${encodeURIComponent(id)}?returnTo=${encodeURIComponent('/lab')}`;
}

export interface AttentionInput {
	/** Only strategies the Forge lists; the explainer also reports non-pipeline scratch rows. */
	activeIds: Set<string>;
	explain: PipelineExplainStrategy[];
	fleet: LiveFleet | null;
	nowWorking: NowWorkingRow[];
	rows: ManagerRow[];
	health: HealthStatusResponse | null;
	nameOf: (id: string) => string;
}

export function buildAttention(input: AttentionInput): AttentionItem[] {
	const items: AttentionItem[] = [];
	const { activeIds, nameOf } = input;

	for (const entry of input.explain) {
		if (!activeIds.has(entry.id)) continue;
		const approval = entry.pending_approval;
		if (approval) {
			items.push({
				key: `approval:${approval.id}`,
				kind: 'approval',
				tone: 'caution',
				strategyId: entry.id,
				title: nameOf(entry.id),
				meta: `${entry.id} · ${stageLabel(entry.stage)}`,
				detail: `${capitalize(approvalTypeLabel(approval.approval_type))}${approval.requested_status ? ` → ${stageLabel(approval.requested_status).toLowerCase()}` : ''}`,
				actionLabel: 'Decide',
				href: `/agents?decision=${encodeURIComponent(String(approval.id))}#decisions`,
			});
			continue;
		}
		if (entry.status === 'ready' && entry.stage === 'paper') {
			const checks = entry.evidence?.probation;
			if (checks?.eligible === false || checks?.failing?.length) continue;
			// With automatic probation off, a paper strategy that passes every
			// probation check waits for the operator: that is a decision to surface.
			items.push({
				key: `probation:${entry.id}`,
				kind: 'probation',
				tone: 'ok',
				strategyId: entry.id,
				title: nameOf(entry.id),
				meta: `${entry.id} · ${stageLabel(entry.stage)}`,
				detail: 'Ready for probation: every check passes',
				actionLabel: 'Start probation',
				href: containerHref(entry.id),
			});
		} else if (entry.stage === 'paper' && (entry.status === 'blocked_merit' || entry.status === 'slot_contention')) {
			// A paper strategy short of probation keeps paper trading on its own.
			// Only a blocker that waiting cannot fix is the operator's to decide.
			const actionable = paperActionableBlockers(entry);
			if (!actionable) continue;
			items.push({
				key: `${entry.status === 'slot_contention' ? 'slot' : 'blocked'}:${entry.id}`,
				kind: 'blocked',
				tone: entry.status === 'slot_contention' ? 'caution' : 'fail',
				strategyId: entry.id,
				title: nameOf(entry.id),
				meta: `${entry.id} · ${stageLabel(entry.stage)}`,
				detail: cleanReason(actionable.map((b) => b.reason).join('; ')) || 'Missed a quality bar',
				actionLabel: 'Decide',
				href: containerHref(entry.id),
			});
		} else if (entry.status === 'blocked_merit') {
			items.push({
				key: `blocked:${entry.id}`,
				kind: 'blocked',
				tone: 'fail',
				strategyId: entry.id,
				title: nameOf(entry.id),
				meta: `${entry.id} · ${stageLabel(entry.stage)}`,
				detail: cleanReason(entry.gate_reason || entry.blockers?.[0]?.reason) || 'Missed a quality bar',
				actionLabel: 'Decide',
				href: containerHref(entry.id),
			});
		} else if (entry.status === 'slot_contention') {
			items.push({
				key: `slot:${entry.id}`,
				kind: 'blocked',
				tone: 'caution',
				strategyId: entry.id,
				title: nameOf(entry.id),
				meta: `${entry.id} · ${stageLabel(entry.stage)}`,
				detail: cleanReason(entry.gate_reason) || 'Another strategy holds its slot',
				actionLabel: 'Decide',
				href: containerHref(entry.id),
			});
		}
	}

	for (const live of input.fleet?.strategies ?? []) {
		if (live.state !== 'stale' && live.state !== 'blocked') continue;
		const refused = live.blocked_entries;
		const detail =
			live.state === 'stale'
				? `Live scanner has not evaluated it recently${live.open_trade_ids?.length ? ' — with a position open' : ''}`
				: `${refused?.count ?? 0} live entr${refused?.count === 1 ? 'y' : 'ies'} refused in ${refused?.window_days ?? 30}d — ${cleanReason(refused?.top_reason || refused?.last_reason) || 'see the strategy page'}`;
		items.push({
			key: `live:${live.strategy_id}`,
			kind: 'live',
			tone: live.state === 'stale' ? 'fail' : 'caution',
			strategyId: live.strategy_id,
			title: nameOf(live.strategy_id),
			meta: `${live.strategy_id} · Live`,
			detail,
			actionLabel: 'Open',
			href: containerHref(live.strategy_id),
		});
	}

	for (const work of input.nowWorking) {
		if (!work.current_task?.stalled) continue;
		const hasStrategy = !String(work.strategy_id).startsWith('task-');
		items.push({
			key: `stalled:${work.strategy_id}:${work.current_task.type}`,
			kind: 'stalled',
			tone: 'fail',
			strategyId: hasStrategy ? work.strategy_id : null,
			title: hasStrategy ? nameOf(work.strategy_id) : work.name,
			meta: hasStrategy ? work.strategy_id : 'Engine',
			detail: `${taskLabel(work.current_task.type)} stalled`,
			actionLabel: 'Inspect',
			href: hasStrategy ? containerHref(work.strategy_id) : '/pipeline?tab=pipeline',
		});
	}

	for (const row of input.rows) {
		if ((row.recovery_status ?? '').toLowerCase() !== 'exhausted') continue;
		items.push({
			key: `recovery:${row.id}`,
			kind: 'recovery',
			tone: 'fail',
			strategyId: row.id,
			title: nameOf(row.id),
			meta: row.id,
			detail: row.recovery_last_error ? `Recovery gave up — ${cleanReason(row.recovery_last_error)}` : 'Automatic recovery gave up',
			actionLabel: 'Open',
			href: containerHref(row.id),
		});
	}

	for (const check of input.health?.data_checks ?? []) {
		if (check.passed || check.severity !== 'critical') continue;
		items.push({
			key: `health:${check.name}`,
			kind: 'health',
			tone: 'fail',
			strategyId: null,
			title: friendlyName(check.name),
			meta: 'System',
			detail: check.detail,
			actionLabel: 'Open diagnostics',
			href: '/diagnostics',
		});
	}

	return items.sort((a, b) => KIND_RANK[a.kind] - KIND_RANK[b.kind]);
}

// Blockers that keep a paper strategy out of probation but are not a decision:
// the strategy keeps paper trading and shows under Blocked, where the strategy
// page still offers the manual fix (re-run the backtest, or archive it).
const BLOCKED_NOT_NEEDS_YOU = new Set([
	'backtest_rebuild_failed',
	'backtest_too_few_trades',
	'missing_backtest_trades',
	'robustness_failed',
	'robustness_missing',
]);

/**
 * The paper blockers worth the operator's time, or null when the strategy is
 * only waiting on its paper results (losing paper, too few matching trades,
 * a cooldown). Room on the live account only matters once nothing else waits,
 * so a slot conflict beside a wait stays off the list too. With no blocker
 * detail at all, the status is trusted as is.
 */
function paperActionableBlockers(entry: PipelineExplainStrategy): PipelineExplainBlocker[] | null {
	const blockers = (entry.blockers ?? []).filter((b) => !BLOCKED_NOT_NEEDS_YOU.has(b.code));
	if (blockers.length === 0 && (entry.blockers ?? []).length > 0) return null;
	if (blockers.length === 0) {
		return [{ reason: entry.gate_reason ?? '', code: '', kind: 'merit', source: '', action: null }];
	}
	const waits = blockers.filter((b) => b.action?.key === 'wait');
	// A thin backtest edge is the operator's call only once paper has nothing
	// else to wait for; the held-back test waits on the other checks, so it
	// does not count.
	const stillWaiting = waits.some((b) => b.code !== 'holdout_pending');
	const actionable = blockers.filter(
		(b) =>
			b.action?.key !== 'wait' &&
			!(waits.length > 0 && b.kind === 'contention') &&
			!(stillWaiting && b.code === 'edge_below_costs'),
	);
	return actionable.length > 0 ? actionable : null;
}

function capitalize(text: string): string {
	return text.charAt(0).toUpperCase() + text.slice(1);
}

export function friendlyName(name: string): string {
	return name
		.replace(/^bot:/, '')
		.replace(/_/g, ' ')
		.replace(/\b\w/g, (c) => c.toUpperCase());
}

const TASK_LABELS: Record<string, string> = {
	'forven-testing-cycle': 'Testing cycle',
	'forven-gauntlet': 'Gauntlet run',
	walk_forward: 'Walk-forward',
	monte_carlo: 'Monte Carlo',
	parameter_jitter: 'Parameter jitter',
	cost_stress: 'Cost stress',
	regime_split: 'Regime split',
	optimization: 'Optimization',
	backtest: 'Backtest',
};

/** "forven-testing-cycle" → "Testing cycle". */
export function taskLabel(type: string | null | undefined): string {
	const key = String(type ?? '').trim();
	if (!key) return 'Task';
	if (TASK_LABELS[key]) return TASK_LABELS[key];
	const words = key.replace(/^forven[-_]/, '').replace(/[-_]+/g, ' ').trim();
	return words.charAt(0).toUpperCase() + words.slice(1);
}
