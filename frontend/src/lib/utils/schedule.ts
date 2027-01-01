// Helpers for displaying and entering scheduler timing in plain minutes.
//
// Scheduler intervals are stored as integer-millisecond strings. The UI uses
// minutes for editing and shows the recorded scheduler outcome separately.

export function normalizeSchedulerStatus(value: unknown): string {
	return typeof value === 'string' ? value.trim().toLowerCase() : '';
}

export function schedulerStatusFailed(value: unknown): boolean {
	return ['error', 'failed', 'timeout'].includes(normalizeSchedulerStatus(value));
}

/** Convert a stored interval to minutes without rounding away seconds. */
export function msToMinutes(ms: string | number | null | undefined): string {
	const raw = Number(ms);
	if (!Number.isFinite(raw) || raw <= 0) return '';
	return String(raw / 60000);
}

/** Convert a minutes value entered in the UI to a millisecond-interval string for the backend. Returns '' when invalid. */
export function minutesToMs(minutes: string | number | null | undefined): string {
	const m = Number(minutes);
	if (!Number.isFinite(m) || m <= 0) return '';
	const ms = Math.round(m * 60000);
	return Number.isSafeInteger(ms) && ms > 0 ? String(ms) : '';
}

/** Human-readable interval label from a millisecond value, e.g. "every 30m" / "every 2h" / "every 1d". */
export function formatIntervalMs(ms: string | number | null | undefined): string {
	const raw = Number(ms);
	if (!Number.isFinite(raw) || raw <= 0) return String(ms ?? '').trim() || '--';
	for (const [size, unit] of [[86_400_000, 'd'], [3_600_000, 'h'], [60_000, 'm'], [1000, 's']] as const) {
		if (raw % size === 0) return `every ${raw / size}${unit}`;
	}
	return `every ${raw}ms`;
}
