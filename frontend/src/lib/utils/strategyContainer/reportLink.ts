import type { BacktestResult } from '$lib/api/types';

export { localReturnPath } from '$lib/utils/navigationLinks';

export function validReportId(id: string): boolean {
	return /^[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,254}$/.test(id);
}

export function offlineExample(item: { result_type?: string; config?: Record<string, unknown> } | null): boolean {
	return item?.result_type?.toLowerCase() === 'example' || item?.config?.offline_example === true;
}

const COMPLETED = new Set(['succeeded', 'success', 'pass', 'passed', 'done', 'completed', 'complete']);

/** Historical simulations can supply a draft, but only a regular completed backtest can be pinned. */
export function baselineEligible(item: {
	result_type?: string; deleted_at?: string | null; config?: Record<string, unknown>; metrics?: Record<string, unknown>;
}): boolean {
	if (String(item.result_type ?? 'backtest').trim().toLowerCase() !== 'backtest'
		|| item.deleted_at || item.config?.what_if || item.config?.offline_example) return false;
	return [item.config, item.metrics].every((part) => {
		const status = String(part?.status ?? '').trim().toLowerCase();
		return !part?.error && (!status || COMPLETED.has(status));
	});
}

/** A URL never changes the pinned reference, the draft or which runs count as evidence. */
export function assertLinkedReport(result: BacktestResult, resultId: string, owner: string): void {
	const actual = String(result?.result_id || result?.id || '').trim();
	const strategyId = String(result?.strategy_id || '').trim() || String(result?.lifecycle_strategy_id || '').trim();
	if (!owner || strategyId !== owner || actual !== resultId || (result.id && result.id !== resultId)
		|| !['backtest', 'example'].includes(String(result.result_type || 'backtest').toLowerCase())) {
		throw new Error('This report does not match the selected strategy and run. Choose a saved backtest from history.');
	}
}
