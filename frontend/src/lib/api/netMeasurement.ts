/** Amounts are USD. A measured subtotal never stands in for an incomplete full total. */
export interface NetMeasurement {
	measurement_status?: 'no_closes' | 'complete' | 'partial' | 'unavailable';
	measured_count?: number;
	incomplete_count?: number;
	measured_net_pnl_usd?: number | null;
}

/** Keep the full paper result nullable across both session and per-coin responses. */
export function parseRealized(row: Record<string, unknown>): NetMeasurement & { realized_pnl_usd: number | null } {
	const amount = (raw: unknown) => {
		if ((typeof raw !== 'number' && typeof raw !== 'string') || !String(raw).trim()) return null;
		const value = Number(raw);
		return Number.isFinite(value) ? value : null;
	};
	const status = row.measurement_status;
	const result: NetMeasurement = {};
	if (status === 'complete' || status === 'no_closes' || status === 'partial' || status === 'unavailable') {
		result.measurement_status = status;
	}
	for (const key of ['measured_count', 'incomplete_count'] as const) {
		const n = amount(row[key]);
		if (n !== null && Number.isSafeInteger(n) && n >= 0) result[key] = n;
	}
	if ('measured_net_pnl_usd' in row) result.measured_net_pnl_usd = amount(row.measured_net_pnl_usd);
	const complete = status == null || status === 'complete' || status === 'no_closes';
	return {
		...result,
		realized_pnl_usd: complete && !result.incomplete_count ? amount(row.realized_pnl_usd) : null,
	};
}
