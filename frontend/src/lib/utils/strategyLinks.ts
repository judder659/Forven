export function normalizeStrategyId(strategyId: unknown): string {
	return String(strategyId ?? '').trim();
}

export function buildStrategyHref(
	strategyId: unknown,
	options?: {
		returnTo?: string | null;
		resultId?: string | null;
	}
): string {
	const normalizedId = normalizeStrategyId(strategyId);
	if (!normalizedId || normalizedId === '.' || normalizedId === '..') return '';

	const base = `/lab/strategy/${encodeURIComponent(normalizedId)}`;
	const normalizedReturnTo = typeof options?.returnTo === 'string'
		? options.returnTo.trim()
		: '';
	const query: string[] = [];
	if (normalizedReturnTo) query.push(`returnTo=${encodeURIComponent(normalizedReturnTo)}`);
	const resultId = options?.resultId?.trim();
	if (resultId) query.push(`resultId=${encodeURIComponent(resultId)}`);
	return query.length ? `${base}?${query.join('&')}` : base;
}
