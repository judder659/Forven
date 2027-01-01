import { persistedStage } from './lifecyclePresentation';

/**
 * Utility functions for strategy and metrics handling in the Forven frontend.
 */

export interface ManagerRow {
	id: string;
	name: string;
	// Operator-editable friendly name; null = fall back to `name`.
	display_name: string | null;
	hypothesis_id: string | null;
	hypothesis_display_id?: string | null;
	symbol: string;
	timeframe: string;
	// Strategy type key (e.g. 'sol_kc69704_pullback_thrust'); the Forge humanizes it into a title.
	type: string | null;
	stage: string;
	// `untestable:<code>: <why>` when the strategy was archived without a fair
	// test (broken code, lookahead leak, missing data, not enough history).
	status_reason: string | null;
	// Free-text notes; on an archived strategy this is the archival sentence (why it was retired).
	notes: string | null;
	source: string | null;
	source_ref: string | null;
	has_backtest_results: boolean;
	created_at: string;
	// When the strategy entered its current stage (for the graveyard: when it was archived).
	stage_changed_at: string | null;
	deleted_at?: string;
	recovery_active: boolean;
	recovery_status: string | null;
	recovery_attempt_count: number;
	recovery_last_error: string | null;
	recovery_cooldown_until: string | null;
	annualized_return: number | null;
	in_sample_cagr: number | null;
	out_of_sample_cagr: number | null;
	sharpe_ratio: number | null;
	in_sample_sharpe: number | null;
	out_of_sample_sharpe: number | null;
	robustness_score: number | null;
	// Last computed Deflated Sharpe snapshot (0-1); null = never computed.
	deflated_sharpe: number | null;
	total_return: number | null;
	max_drawdown: number | null;
	win_rate: number | null;
	total_trades: number | null;
	profit_factor: number | null;
	profit_factor_is_infinite: boolean;
	cagr_is_reliable: boolean;
	sharpe_is_reliable: boolean;
	sharpe_is_approximation: boolean;
	max_drawdown_is_approximation: boolean;
	backtest_months: number | null;
	backtest_start?: string | null;
	backtest_end?: string | null;
}

/**
 * Backtest trades per month: how active a strategy is, comparable across
 * strategies tested over different window lengths. Null when either input is
 * missing or the window is shorter than one month.
 */
export function tradesPerMonth(row: Pick<ManagerRow, 'total_trades' | 'backtest_months'>): number | null {
	const trades = row.total_trades;
	const months = row.backtest_months;
	if (trades === null || months === null || !Number.isFinite(trades) || !Number.isFinite(months) || months < 1 || trades < 0 || !Number.isInteger(trades)) {
		return null;
	}
	return trades / months;
}

export function parseMetric(val: unknown, fallback: number | null = null): number | null {
	if (typeof val === 'number') return Number.isFinite(val) ? val : fallback;
	if (typeof val === 'string' && val.trim()) {
		const parsed = Number(val);
		return Number.isFinite(parsed) ? parsed : fallback;
	}
	return fallback;
}

export function asMetricRecord(value: unknown): Record<string, unknown> {
	if (value && typeof value === 'object' && !Array.isArray(value)) {
		return value as Record<string, unknown>;
	}
	if (typeof value === 'string' && value.trim()) {
		try {
			const parsed = JSON.parse(value);
			if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
				return parsed as Record<string, unknown>;
			}
		} catch {
			return {};
		}
	}
	return {};
}

export function readMetricFromSources(
	row: Record<string, unknown>,
	sources: Record<string, unknown>[],
	keys: string[],
	fallback: number | null = null
): number | null {
	for (const key of keys) {
		const topLevel = parseMetric(row[key], Number.NaN);
		if (topLevel !== null && Number.isFinite(topLevel)) return topLevel;
		for (const source of sources) {
			const value = parseMetric(source[key], Number.NaN);
			if (value !== null && Number.isFinite(value)) return value;
		}
	}
	return fallback;
}

/**
 * Detect whether a metrics bag uses ratio scale (win_rate=0.48 → 48%) or
 * percent-points scale (win_rate=48 → 48%). Returns null when no win_rate
 * signal is available to judge.
 */
function inferRatioScale(bag: Record<string, unknown>): boolean | null {
	for (const key of ['win_rate', 'winRate', 'win_rate_pct']) {
		if (!(key in bag)) continue;
		const v = parseMetric(bag[key], Number.NaN);
		if (v === null || !Number.isFinite(v)) continue;
		return Math.abs(v) <= 1;
	}
	return null;
}

function normalizePercentValue(bag: Record<string, unknown>, key: string, value: number): number {
	if (key === 'win_rate' || key === 'winRate' || key === 'win_rate_pct') {
		return Math.abs(value) <= 1 ? value * 100 : value;
	}
	const ratioScale = inferRatioScale(bag);
	const percentLikeKey = key.endsWith('_pct') || key === 'total_return' || key === 'pnl_pct' || key === 'max_drawdown';
	if (percentLikeKey && ratioScale === true) return value * 100;
	if (percentLikeKey && ratioScale === false) return value;
	// Canonical engine metrics store ratios even when a sample has no win rate.
	if (key.endsWith('_pct') && ('backtest_months' in bag || 'start_date' in bag)) return value * 100;
	if (key.endsWith('_pct') && Math.abs(value) <= 1) return value * 100;
	return value;
}

export function readPercentMetricFromSources(
	row: Record<string, unknown>,
	sources: Record<string, unknown>[],
	keys: string[],
	fallback: number | null = null
): number | null {
	for (const key of keys) {
		const topLevel = parseMetric(row[key], Number.NaN);
		if (topLevel !== null && Number.isFinite(topLevel)) {
			return normalizePercentValue(row, key, topLevel);
		}
		for (const source of sources) {
			const value = parseMetric(source[key], Number.NaN);
			if (value !== null && Number.isFinite(value)) {
				return normalizePercentValue(source, key, value);
			}
		}
	}
	return fallback;
}

export function readNestedMetricFromSources(
	row: Record<string, unknown>,
	sources: Record<string, unknown>[],
	parentKeys: string[],
	metricKeys: string[],
	fallback: number | null = null
): number | null {
	const records = [row, ...sources];
	for (const record of records) {
		for (const parentKey of parentKeys) {
			const parent = asMetricRecord(record[parentKey]);
			if (!parent || Object.keys(parent).length === 0) continue;
			for (const metricKey of metricKeys) {
				const value = parseMetric(parent[metricKey], Number.NaN);
				if (value !== null && Number.isFinite(value)) return value;
			}
		}
	}
	return fallback;
}

const MONTH_MS = 30.4375 * 86_400_000;

function utcTime(value: unknown): number | null {
	if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:[T ]|$)/.test(value)) return null;
	const iso = value.length === 10 || /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : value + 'Z';
	const t = Date.parse(iso);
	return Number.isFinite(t) ? t : null;
}

/** Only the result supplying the totals may supply their denominator. */
function comparisonWindow(metrics: Record<string, unknown>, totalPercent: number | null) {
	const first = asMetricRecord(metrics.in_sample);
	const last = asMetricRecord(metrics.out_of_sample);
	const paired = Object.keys(first).length > 0 && Object.keys(last).length > 0;
	// Whole-window reports keep an empty training section, sometimes with
	// warmup dates. A real split still counts a quiet first period.
	const whole = paired && metrics.scored_window === 'whole'
		&& first.total_trades === 0 && first.total_return_pct === 0
		&& (!metrics.start_date || metrics.start_date === last.start_date);
	const split = paired && !whole;
	const parts = whole ? [last] : split ? [first, last] : [metrics];
	const start = utcTime(parts[0].start_date);
	const end = utcTime(parts[parts.length - 1].end_date);
	const valid = start !== null && end !== null && end > start;
	const span = (part: Record<string, unknown>): number | null => {
		const reported = parseMetric(part.backtest_months);
		if (reported !== null) return reported > 0 ? reported : null;
		const a = utcTime(part.start_date);
		const b = utcTime(part.end_date);
		return a !== null && b !== null && b > a ? (b - a) / MONTH_MS : null;
	};
	const durations = parts.map(span);
	const months = durations.every(m => m !== null) ? durations.reduce((sum, m) => sum + m, 0) : null;
	const totalKnown = !paired || parts.every(part => parseMetric(part.total_return_pct) !== null);
	const reliable = months !== null && months >= 3 && (split || parts[0].annualized_return_reliable !== false);
	const rate = reliable && totalKnown && totalPercent !== null && totalPercent >= -100
		? Math.expm1(Math.log1p(totalPercent / 100) * (12 / months)) * 100 : null;
	return {
		backtest_months: months,
		backtest_start: valid ? new Date(start).toISOString().slice(0, 10) : null,
		backtest_end: valid ? new Date(end).toISOString().slice(0, 10) : null,
		annualized_return: rate !== null && Number.isFinite(rate) ? rate : null,
	};
}

/**
 * Normalizes a strategy row from the API into a consistent ManagerRow format.
 */
export function parseManagerRow(raw: any, deletedAt?: string): ManagerRow {
	const row = (raw && typeof raw === 'object') ? (raw as Record<string, unknown>) : {};
	const metricSources = [
		asMetricRecord(row.metrics),
		asMetricRecord(row.quick_metrics),
		asMetricRecord(row.latest_metrics),
		asMetricRecord(row.backtest_metrics),
		asMetricRecord(row.metrics_json),
		asMetricRecord(row.quick_metrics_json),
		asMetricRecord(row.latest_metrics_json),
		asMetricRecord(row.backtest_metrics_json),
	];

	const sharpe = readMetricFromSources(row, metricSources, ['sharpe_ratio', 'sharpe']);
	const returnKeys = ['total_return_pct', 'pnl_pct', 'return_pct', 'total_return'];
	const countKeys = ['total_trades', 'trades', 'trade_count'];
	const basis = [row, ...metricSources].find(source =>
		[...returnKeys, ...countKeys].some(key => parseMetric(source[key]) !== null)) ?? {};
	const ret = readPercentMetricFromSources(basis, [], returnKeys);
	const period = comparisonWindow(basis, ret);
	const ddRaw = readPercentMetricFromSources(row, metricSources, ['max_drawdown_pct', 'drawdown_pct', 'max_drawdown']);
	const dd = ddRaw !== null && Number.isFinite(ddRaw)
		? Math.max(0, Math.min(Math.abs(ddRaw), 100))
		: null;
	const wr = readPercentMetricFromSources(row, metricSources, ['win_rate', 'winRate']);
	const trades = readMetricFromSources(basis, [], countKeys);
	const pfRaw = readMetricFromSources(row, metricSources, ['profit_factor', 'profitFactor', 'pf']);
	const pf = pfRaw !== null && Number.isFinite(pfRaw) ? pfRaw : null;

	const readBooleanFromSources = (key: string): boolean | null => {
		const check = (val: unknown): boolean | null =>
			typeof val === 'boolean' ? val : null;
		const top = check((row as Record<string, unknown>)[key]);
		if (top !== null) return top;
		for (const src of metricSources) {
			const found = check(src[key]);
			if (found !== null) return found;
		}
		return null;
	};

	const profitFactorIsInfinite =
		readBooleanFromSources('profit_factor_is_infinite') === true ||
		(pfRaw !== null && !Number.isFinite(pfRaw));
	const sharpeReliableFlag = readBooleanFromSources('sharpe_is_reliable');
	const sharpeIsReliable =
		sharpeReliableFlag !== null
			? sharpeReliableFlag
			: (readMetricFromSources(row, metricSources, ['total_trades', 'trades']) ?? 0) >= 20;

	const inSampleSharpe = readMetricFromSources(
		row,
		metricSources,
		['in_sample_sharpe', 'is_sharpe', 'is_sharpe_ratio'],
		readNestedMetricFromSources(row, metricSources, ['in_sample', 'is_metrics', 'inSample'], ['sharpe_ratio', 'sharpe'])
	);

	const inSampleCagr = readPercentMetricFromSources(
		row,
		metricSources,
		['in_sample_annualized_return_pct', 'is_annualized_return_pct', 'is_cagr'],
		(() => {
			const records = [row, ...metricSources];
			for (const record of records) {
				for (const parentKey of ['in_sample', 'is_metrics', 'inSample']) {
					const parent = asMetricRecord(record[parentKey]);
					if (!parent || Object.keys(parent).length === 0) continue;
					const v = parseMetric(parent['annualized_return_pct'], Number.NaN);
					if (v !== null && Number.isFinite(v)) {
						return normalizePercentValue(parent, 'annualized_return_pct', v);
					}
				}
			}
			return null;
		})()
	);

	const outOfSampleSharpe = readMetricFromSources(
		row,
		metricSources,
		['out_of_sample_sharpe', 'oos_sharpe', 'oos_sharpe_ratio'],
		readNestedMetricFromSources(row, metricSources, ['out_of_sample', 'oos_metrics', 'outOfSample'], ['sharpe_ratio', 'sharpe'])
	);

	const outOfSampleCagr = readPercentMetricFromSources(
		row,
		metricSources,
		['out_of_sample_annualized_return_pct', 'oos_annualized_return_pct', 'oos_cagr'],
		(() => {
			const records = [row, ...metricSources];
			for (const record of records) {
				for (const parentKey of ['out_of_sample', 'oos_metrics', 'outOfSample']) {
					const parent = asMetricRecord(record[parentKey]);
					if (!parent || Object.keys(parent).length === 0) continue;
					const v = parseMetric(parent['annualized_return_pct'], Number.NaN);
					if (v !== null && Number.isFinite(v)) {
						return normalizePercentValue(parent, 'annualized_return_pct', v);
					}
				}
			}
			return null;
		})()
	);
	
	const robustnessRaw = readMetricFromSources(
		row,
		metricSources,
		['composite_robustness_score', 'robustness_score', 'robustness', 'gauntlet_score']
	);
	const robustness = robustnessRaw !== null && Number.isFinite(robustnessRaw)
		? (Math.abs(robustnessRaw) <= 1.0 ? robustnessRaw * 100 : robustnessRaw)
		: null;

	return {
		id: String(raw.id || ''),
		name: String(raw.name || raw.id || 'Unnamed Strategy'),
		display_name: raw.display_name ? String(raw.display_name).trim() || null : null,
		hypothesis_id: raw.hypothesis_id ? String(raw.hypothesis_id) : null,
		hypothesis_display_id: raw.hypothesis_display_id ? String(raw.hypothesis_display_id) : null,
		symbol: String(raw.symbol || 'MULTI'),
		timeframe: String(raw.timeframe || '1h'),
		type: typeof raw.type === 'string' && raw.type.trim() ? raw.type.trim() : null,
		stage: String(raw.stage || raw.status || 'unknown'),
		status_reason: typeof raw.status_reason === 'string' && raw.status_reason.trim() ? raw.status_reason : null,
		notes: typeof raw.notes === 'string' && raw.notes.trim() ? raw.notes : null,
		source: raw.source ? String(raw.source) : null,
		source_ref: raw.source_ref ? String(raw.source_ref) : null,
		has_backtest_results: Boolean(raw.has_backtest_results ?? raw.best_backtest_result_id),
		created_at: String(raw.created_at || ''),
		stage_changed_at: typeof raw.stage_changed_at === 'string' && raw.stage_changed_at.trim() ? raw.stage_changed_at : null,
		deleted_at: deletedAt,
		recovery_active: Boolean(raw.recovery_active),
		recovery_status: typeof raw.recovery_status === 'string' ? raw.recovery_status : null,
		recovery_attempt_count: Number(raw.recovery_attempt_count ?? 0),
		recovery_last_error: typeof raw.recovery_last_error === 'string' ? raw.recovery_last_error : null,
		recovery_cooldown_until: typeof raw.recovery_cooldown_until === 'string' ? raw.recovery_cooldown_until : null,
		...period,
		in_sample_cagr: inSampleCagr,
		out_of_sample_cagr: outOfSampleCagr,
		sharpe_ratio: sharpe,
		in_sample_sharpe: inSampleSharpe,
		out_of_sample_sharpe: outOfSampleSharpe,
		robustness_score: robustness,
		deflated_sharpe: readMetricFromSources(row, metricSources, ['deflated_sharpe']),
		total_return: ret,
		max_drawdown: dd,
		win_rate: wr,
		total_trades: trades,
		profit_factor: pf,
		profit_factor_is_infinite: profitFactorIsInfinite,
		cagr_is_reliable: period.annualized_return !== null,
		sharpe_is_reliable: sharpeIsReliable,
		sharpe_is_approximation: readBooleanFromSources('sharpe_is_approximation') === true,
		max_drawdown_is_approximation: readBooleanFromSources('max_drawdown_is_approximation') === true,
	};
}

export function normalizeStage(value: string | null | undefined): string {
	return persistedStage(value) ?? 'quick_screen';
}

export function isArchivedStage(stage: string): boolean {
	const normalized = normalizeStage(stage);
	return normalized === 'archived' || normalized === 'rejected' || normalized === 'backtest_failed';
}

const UNTESTABLE_PREFIX = 'untestable:';

/** True when a graveyard row never got a fair test (not a merit failure). */
export function isUntestable(row: { status_reason: string | null }): boolean {
	return (row.status_reason ?? '').trim().toLowerCase().startsWith(UNTESTABLE_PREFIX);
}

/** The human-readable part of an untestable status_reason ("<why>"), or null. */
export function untestableReason(row: { status_reason: string | null }): string | null {
	if (!isUntestable(row)) return null;
	const body = (row.status_reason ?? '').trim().slice(UNTESTABLE_PREFIX.length);
	const split = body.indexOf(': ');
	return (split >= 0 ? body.slice(split + 2) : body).trim() || null;
}

export function stageClass(stage: string): string {
	const norm = normalizeStage(stage);
	switch (norm) {
		case 'quick_screen': return 'text-cyan-300 border-cyan-700 bg-cyan-900/20';
		case 'gauntlet': return 'text-orange-300 border-orange-700 bg-orange-900/20';
		case 'paper': return 'text-blue-300 border-blue-700 bg-blue-900/20';
		case 'live_graduated': return 'text-emerald-300 border-emerald-700 bg-emerald-900/20';
		case 'archived': return 'text-sc-ink2 border-sc-line2 bg-sc-panel2/20';
		case 'rejected': return 'text-red-400 border-red-900 bg-red-950/20';
		default: return 'text-sc-ink2 border-sc-line2';
	}
}
