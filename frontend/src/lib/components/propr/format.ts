const date = new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const cash = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
type Value = number | null | undefined;
export const measured = (v: Value): v is number => typeof v === 'number' && Number.isFinite(v);
export const fmtUsd = (v: Value) => measured(v) ? (v < 0 ? '−$' : '$') + cash.format(Math.abs(v)) : '—';
export const signedUsd = (v: Value) => (measured(v) && v > 0 ? '+' : '') + fmtUsd(v);
export const fmtNum = (v: Value, digits = 2) => measured(v) ? v.toFixed(digits) : '—';
export function fmtR(v: Value, digits = 2): string {
	if (!measured(v)) return '—';
	// Fees on a small or flat result can be meaningful even below 0.01 R.
	const precision = v && Math.abs(v) < 10 ** -digits ? Math.max(digits, 3) : digits;
	return (v > 0 ? '+' : '') + fmtNum(v, precision) + 'R';
}
export const toneOf = (v: Value) => !measured(v) || !v ? 'text-sc-ink2' : v > 0 ? 'text-emerald-400' : 'text-red-400';
export function timestamp(value: unknown): number {
	if (typeof value !== 'number' && typeof value !== 'string') return NaN;
	const text = String(value).trim();
	return /^(?:\d{10}|\d{13})$/.test(text) ? Number(text) * (text.length === 10 ? 1000 : 1) : Date.parse(text);
}
export function fmtWhen(value: unknown): string {
	const time = timestamp(value);
	return Number.isFinite(time) ? date.format(time) + ' UTC' : '—';
}
export function fmtPrice(value: Value): string {
	return measured(value) ? value.toLocaleString('en-US', { maximumSignificantDigits: 8 }) : '—';
}
