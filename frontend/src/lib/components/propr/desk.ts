import type { ProprMirror, ProprMirrorTradeState, ProprOverview, ProprRun, ProprStatus } from '$lib/api/propr';
import { schedulerStatusFailed } from '$lib/utils/schedule';
import { fmtWhen, timestamp } from './format';

type Scope = { account_id?: string | null; attempt_id?: string | null };

export function sameChallenge(data: Scope, status?: ProprStatus): boolean {
	if (!data.account_id) return !data.attempt_id || data.attempt_id === status?.attempt_id;
	return data.account_id === status?.account_id && (data.attempt_id ?? null) === (status.attempt_id ?? null);
}

/** Do not attach an earlier account's history to the new challenge while sections reload. */
export function currentMirror(raw: ProprMirror | null, overview: ProprOverview | null): ProprMirror | null {
	if (!raw) return null;
	const status = overview?.status;
	const ownsMirror = sameChallenge(raw, status);
	const ownsLimits = raw.halt?.account_id ? sameChallenge(raw.halt, status) : ownsMirror && !raw.revision;
	const ownsLedger = (row: Scope) => {
		if (!ownsMirror) return false;
		// Upgraded records can predate per-leg attempt IDs. Their account
		// must agree with the verified challenge bound to the active ledger.
		if (row.account_id && !row.attempt_id && raw.account_id) return row.account_id === raw.account_id;
		return sameChallenge(row, status);
	};
	const state = Object.fromEntries(Object.entries(raw.state ?? {}).filter(([, row]) =>
		row && typeof row.status === 'string' && ownsLedger(row)));
	const unmanaged = Object.fromEntries(Object.entries(raw.unmanaged ?? {}).filter(([, row]) => {
		if (!ownsMirror || !row || typeof row !== 'object') return false;
		return ownsLedger(row as Scope);
	}));
	return {
		...raw, state, unmanaged,
		halt: overview?.limits ?? (ownsLimits ? raw.halt : undefined),
		capital_slice: overview?.capital_slice !== undefined ? overview.capital_slice : ownsLimits ? raw.capital_slice : null,
		last_run: ownsMirror ? raw.last_run : null
	};
}

export function needsProtectionReview(row: ProprMirrorTradeState): boolean {
	return !!(row.status === 'close_failed' || row.bracket_cancel_pending ||
		(row.status === 'open' && (row.close_pending || row.stop_unarmed || row.protection_warning ||
			row.bracket_cancel_unverified || row.bracket_resize_pending || row.bracket_review)));
}

export function runCounts(counts: ProprRun['counts']): string {
	const labels = {
		opened: 'opened', closed: 'closed', bracket_filled: 'bracket fills', skipped: 'skipped',
		deferred: 'deferred', errors: 'errors', venue_missing: 'missing at venue',
		bracket_cancel_pending: 'cancellations pending', bracket_cancel_recovered: 'cancellations verified',
		rearmed: 'retries'
	};
	return (Object.keys(labels) as Array<keyof typeof labels>)
		.filter(key => counts?.[key] || key === 'opened' || key === 'closed')
		.map(key => (counts?.[key] ?? 0) + ' ' + (counts?.[key] === 1 && key === 'errors' ? 'error' : labels[key])).join(' · ');
}

export function scheduleStatus(mirror: ProprMirror | null, now: number, preview = false) {
	if (!mirror || (!mirror.enabled && !preview) || mirror.schedule === undefined) return null;
	const job = mirror.schedule;
	if (!job?.enabled) return { warning: true, text: job ? 'Automatic runs are disabled.' : 'No automatic run is scheduled.' };
	if (job.autonomy_paused || (job.autonomy_paused === undefined && job.last_status === 'paused')) {
		return { warning: true, text: 'Manual mode pauses automatic entries, exits and stop checks.' };
	}
	const started = timestamp(job.running_since);
	if (Number.isFinite(started)) return now - started > 180_000
		? { warning: true, text: 'A mirror check has been running for over three minutes.' }
		: { warning: false, text: 'A scheduled check is running.' };
	const next = timestamp(job.next_run_at);
	if (!Number.isFinite(next)) return { warning: true, text: 'Waiting for the scheduler to set the next check.' };
	if (now - next > 90_000) return { warning: true, text: 'The scheduled check is overdue. Check Operations.' };
	const heartbeat = timestamp(job.last_progress_at);
	if (job.last_progress_at !== undefined &&
		(!Number.isFinite(heartbeat) || now - heartbeat > 180_000 || heartbeat - now > 60_000)) {
		return { warning: true, text: 'No recent scheduler activity. Automatic checks are unverified.' };
	}
	if (schedulerStatusFailed(job.last_status)) return { warning: true, text: 'The last scheduled check failed. Review the mirror and open orders.' };
	return { warning: false, text: 'Next scheduled check · ' + fmtWhen(next) };
}
