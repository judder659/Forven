import type { NetMeasurement } from '$lib/api/netMeasurement';

export function hasMissingNet(row?: NetMeasurement | null): boolean {
	return row?.measurement_status === 'partial' || row?.measurement_status === 'unavailable' ||
		(row?.incomplete_count ?? 0) > 0;
}

/** An explicit zero is a measurement. Unknown amounts stay out of totals and win rates. */
export function measuredNet(row?: {
	net_pnl_usd?: number | null;
	measurement_status?: string | null;
	incomplete_count?: number;
} | null): number | null {
	if (!row || (row.incomplete_count ?? 0) > 0) return null;
	if (row.measurement_status != null && row.measurement_status !== 'complete') return null;
	const net = row.net_pnl_usd;
	return typeof net === 'number' && Number.isFinite(net) ? net : null;
}

export function coverageNote(row?: NetMeasurement | null): string {
	if (!row || !hasMissingNet(row)) return '';
	const measured = row.measured_count;
	const missing = row.incomplete_count;
	if (measured == null || missing == null || !measured || missing < 1) return 'Net unavailable';
	return `${measured} of ${measured + missing} closes measured`;
}
