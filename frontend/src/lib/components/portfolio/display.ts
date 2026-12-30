import type { Counts, ViewName } from '$lib/api/portfolio';

export type DisplayValue = number | string | null | undefined;

const dollar = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 4 });
const smallDollar = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 8 });

export function usd(value: DisplayValue): string {
	if (value == null || String(value).trim() === '' || !Number.isFinite(Number(value))) return 'Unknown';
	const amount = Number(value);
	if (amount !== 0 && Math.abs(amount) < 0.00000001) return '$' + value;
	return (Math.abs(amount) < .01 && amount !== 0 ? smallDollar : dollar).format(amount);
}

export function units(value: DisplayValue): string {
	if (value == null || String(value).trim() === '' || !Number.isFinite(Number(value))) return 'Unknown';
	const [whole, fraction] = String(value).split('.');
	if (!fraction || fraction.length <= 8 || /e/i.test(String(value))) return String(value);
	return whole + '.' + fraction.slice(0, 8) + '…';
}

export const stamp = (ms?: number | null) =>
	ms == null || !Number.isFinite(ms) ? 'Unknown' : new Date(ms).toLocaleString(undefined, {
		month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'
	});
export function utcStamp(ms?: number | null): string {
	if (ms == null || !Number.isFinite(new Date(ms).valueOf())) return 'Unknown';
	return new Date(ms).toISOString().replace('T', ' ').replace('Z', ' UTC');
}

export function price(value: DisplayValue): string {
	if (value == null || String(value).trim() === '' || !Number.isFinite(Number(value))) return 'Unknown';
	const amount = Math.abs(Number(value));
	return amount >= 1e-8 && amount < 1 ? smallDollar.format(Number(value)) : usd(value);
}

export const count = (values?: Counts) => Object.values(values ?? {}).reduce((a, b) => a + b, 0);

export function width(value: DisplayValue, max: DisplayValue): string {
	const ratio = Number(value) / Number(max);
	return (Number.isFinite(ratio) ? Math.max(0, Math.min(100, ratio * 100)) : 0) + '%';
}

const names: Record<string, string> = {
	fits: 'Meets minimum', full_short: 'Full request too small', stage_short: 'Stage allowance too small',
	bound_short: 'Other limits too tight', unknown_short: 'Below minimum, cause unclear', unchecked: 'No size evidence',
	wallet_margin_unknown: 'Wallet margin unavailable', wallet_totals_changed: 'Wallet totals disagree',
	risk_settings_invalid: 'Risk limit unavailable',
	below_minimum: 'Below venue minimum', zero_after_rounding: 'Below one lot', precision_unknown: 'Lot size unknown',
	trial_not_registered: 'No matching advance registration', trial_plan_incomplete: 'Incomplete or changed trial plan',
	trial_window_open: 'Evaluation still underway when received', trial_input_changed: 'A different file was submitted first',
	trials_understated: 'More overlapping plans than declared comparisons',
	preflight: 'Entry reserved', leverage_confirmed: 'Leverage confirmed', acknowledged: 'Fill reported, awaiting reconciliation',
	order_scope_changed: 'Order account changed', unmatched_claim: 'Order no longer matches a trade',
	netting_scope_unknown: 'Main wallet identity unverified', submission_unmatched: 'Fill lacks a matching order',
	fill_exceeds_order: 'Filled quantity exceeds order', fill_outside_limit: 'Fill outside price limit',
	valuation_exceeded: 'Fill above valuation limit', stop_risk_exceeded: 'Stop risk above approved amount',
	fill_beyond_stop: 'Fill at or beyond initial stop',
	account_unknown: 'Account unverified', equity_unavailable: 'Equity unverified', protection_unknown: 'Protection unverified',
	watcher_stale: 'Mark watcher overdue', batch_incomplete: 'Scan incomplete', stale_mark: 'Stale prices',
	exit_this_scan: 'Just closed', exit_cooldown: 'Waiting after an exit', position_open: 'Position still open',
	position_rules_missing: 'Position rules missing', holding_period: 'Holding time reached',
	already_evaluated: 'Repeated trigger', opposite_signal: 'Opposite signal',
	working_order_unverified: 'Open order may increase exposure',
	reconciliation_stale: 'Reconciliation overdue', reconciliation_pending: 'Reconciliation pending',
	netting_read_failed: 'Exchange position or order check failed',
	mark_missing: 'Missing price', trading_halted: 'Trading halted', position_mismatch: 'Venue mismatch',
	carry_unpriced: 'Carry needs valuation', carry_pending: 'Carry settlement pending', book_over_limit: 'Limit exceeded',
	submission_unknown: 'Waiting for fill confirmation', entry_refused: 'Entry refused', ranked_out: 'Capacity allocated elsewhere',
	portfolio_budget: 'Portfolio risk limit', terminal: 'Order settled', slot_full: 'No slot available',
	proposed: 'Proposed only', ineligible: 'Ineligible', held: 'Held for review', observed: 'Outcome unconfirmed',
	existing_gate: 'Existing entry gate', receipt_missing: 'Missing receipt', receipt_changed: 'Evidence changed',
	receipt_unverifiable: 'Unverified receipt', stale_equity: 'Equity overdue'
};
export function label(key?: string | null): string {
	if (!key) return 'Unknown';
	const words = key.replaceAll('_', ' ');
	return names[key] ?? words.charAt(0).toUpperCase() + words.slice(1);
}

export function nextStep(key?: string): string {
	if (key === 'position_open') return 'This strategy already holds the asset in this simulation. Its existing exit rules still apply.';
	if (key === 'exit_cooldown') return 'This strategy must wait after closing. Only a fresh signal at or after the cooldown can be sized.';
	if (key === 'exit_this_scan') return 'The simulated position closed during this scan. Its rules require a new scan before another entry.';
	if (key === 'already_evaluated') return 'This trigger was already evaluated. A repeated observation cannot authorize a second entry.';
	if (key === 'working_order_unverified') return 'Check outstanding orders and their child orders. Confirm each can only reduce exposure before adding risk.';
	if (key === 'netting_read_failed')
		return 'Wait for a complete position and order check. Existing stops need verification before adding exposure.';
	if (key === 'reconciliation_pending' || key === 'reconciliation_stale')
		return 'Verify the current account and reconcile its positions and orders. A position display update alone cannot clear the hold.';
	if (key === 'risk_settings_invalid') return 'Check the saved risk limits before adding exposure.';
	if (key === 'wallet_margin_unknown' || key === 'wallet_totals_changed')
		return 'Reconcile the routed wallets. Each needs a fresh equity, margin and position value from the same account update.';
	if (key === 'below_minimum' || key === 'zero_after_rounding')
		return 'The exchange minimum exceeds the permitted size. This skip does not count as a strategy failure. Wait for a new eligible signal.';
	if (key === 'acknowledged')
		return 'Check the reported fill, wallet position and protective stop. The unconfirmed quantity remains reserved.';
	if (key === 'order_scope_changed' || key === 'unmatched_claim')
		return 'Reconcile the original trade and wallet before opening another position.';
	if (key && ['submission_unknown', 'carry_pending', 'preflight', 'leverage_confirmed'].includes(key))
		return 'Keep the outstanding quantity reserved. Confirm the original order and fills before retrying.';
	if (key === 'ranked_out' || key?.includes('full') || key?.includes('pool'))
		return 'Other positions or higher-priority signals used the available capacity. Review the competing allocations below.';
	if (key === 'batch_incomplete') return 'Check missing or failed strategies before comparing allocations.';
	if (key && ['submission_unmatched', 'fill_exceeds_order', 'fill_outside_limit', 'valuation_exceeded', 'stop_risk_exceeded', 'fill_beyond_stop'].includes(key))
		return 'Keep managing this position. Reconcile the order, fills and stop with the approved quantity and limit before adding risk.';
	if (key === 'netting_scope_unknown' || key === 'position_mismatch')
		return 'Verify the main wallet, network and latest exchange positions. Separate wallets cannot cover a main-wallet discrepancy.';
	if (key === 'precision_unknown') return 'Verify the venue tick and lot size. No order is sized from a guessed increment.';
	if (key === 'protection_unknown' || key === 'watcher_stale') return 'Check protective stops, the price feed and the mark watcher before adding exposure.';
	return 'Review the underlying gate and reconcile any missing evidence before adding risk.';
}

export function viewLink(view: ViewName, params: Record<string, string | undefined> = {}) {
	const search = new URLSearchParams({ scope: 'live', portfolio: view });
	for (const [key, value] of Object.entries(params)) if (value) search.set(key, value);
	return '/risk?' + search.toString() + '#portfolio';
}

export const receiptLink = (key: string, extra: Record<string, string | undefined> = {}) =>
	viewLink('decisions', { ...extra, decision: key }).replace('#portfolio', '#allocation-receipt');

export function scanLabel(latest: import('$lib/api/portfolio').PortfolioSnapshot['latest']): string {
	if (!latest) return 'No observed scan yet';
	const all = count(latest.counts);
	if (!latest.complete) return `Incomplete scan · ${latest.received}/${latest.expected} reported`;
	if (!all) return 'No entry signals';
	if (latest.counts.skipped === all) return `All ${all} skipped`;
	return `${all} signals · ${latest.counts.filled ?? 0} filled · ${latest.counts.skipped ?? 0} skipped`;
}
