import type { ResumableTask } from '$lib/api/diagnostics';

export const PROVIDER_RECEIPT_HOLD = 'Reconcile the outstanding provider receipt before resuming this task.';

export function resumeWarning(task: ResumableTask): string {
	const warnings: string[] = [];
	if (['trade_execution', 'phantom_repair', 'execution'].includes(task.type?.trim().toLowerCase() ?? '')) {
		warnings.push('Resuming may repeat an external action such as placing an order. Check its outcome first.');
	}
	if (task.checkpoint_count === 0) {
		warnings.push('No checkpoint saved. Resuming may repeat work.');
	}
	if (task.provider_receipt_hold) {
		warnings.push(PROVIDER_RECEIPT_HOLD);
	} else if (task.review_receipt) {
		warnings.push('A provider receipt is unverified. Check for an existing charge before repeating the request.');
	}
	return warnings.join(' ');
}
