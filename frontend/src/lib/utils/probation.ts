import type { ProbationCheck, ProbationEntryReport, ProbationStatus } from '$lib/api/probation';

type Report = Pick<ProbationEntryReport, 'eligible' | 'checks' | 'failing'>;

/** Never infer permission from an empty list, an old bypassable flag, or an incomplete refresh. */
export function probationChecks(report?: Report | null) {
	const checks = Array.isArray(report?.checks) ? report.checks : [];
	const failed = Array.isArray(report?.failing) ? report.failing : [];
	const pending = new Map<string, ProbationCheck>();
	for (const check of [...failed, ...checks.filter(check => check?.ok !== true)]) {
		if (check?.key) pending.set(check.key, check);
	}
	return {
		ready: report?.eligible === true && checks.length > 0 && checks.every(check => check?.ok === true)
			&& Array.isArray(report.failing) && failed.length === 0,
		failing: [...pending.values()],
	};
}

export function probationPermissions(status: ProbationStatus | null) {
	const entry = probationChecks(status?.entry);
	const graduation = probationChecks(status?.graduation);
	const record = status?.record;
	const paper = status?.stage === 'paper' || status?.stage === 'paper_trading';
	const live = Boolean(status?.stage === 'live_graduated' && status.in_probation && record?.strategy_id === status?.strategy_id);
	const startSize = status?.ladder?.start_size_pct ?? NaN;
	const current = record?.size_pct ?? 0;
	const target = Math.min(status?.ladder_size_pct ?? NaN, status?.ladder?.step_size_pct ?? NaN);
	const limit = status?.max_size_pct;
	const increaseBlocked = status?.size_increase_block || status?.entry_block || record?.state !== 'active';
	// Older servers don't provide a ceiling. Keep reductions available while waiting for a current check.
	const maxSize = !increaseBlocked && typeof limit === 'number' && Number.isFinite(limit) && limit < 100
		? Math.max(current, limit) : current;
	return {
		entry, graduation, maxSize,
		start: paper && !status?.entry_block && status?.in_probation === false && startSize > 0 && startSize < 100 && entry.ready,
		graduate: live && record?.state === 'active' && !status?.entry_block && graduation.ready,
		resumeLadder: live && Number.isFinite(target) && target > 0 && target <= maxSize,
	};
}
