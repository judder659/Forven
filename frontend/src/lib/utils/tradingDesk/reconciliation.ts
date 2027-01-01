import type { PaperPosition, PaperTradingSession } from '$lib/api/paper';

/** A transport success can still describe an order awaiting confirmation. */
export function reconciliationWarning(session: PaperTradingSession): string | null {
	const positions = [session.position, ...(session.positions ?? [])];
	const message = session.warning?.trim() || positions.find(position => position?.warning)?.warning?.trim();
	if (message) return message;
	if (session.pending_close_reconcile || positions.some(position => position?.pending_close_reconcile)) {
		return 'Exit pending. Verify the remaining position and outstanding orders at the venue before retrying.';
	}
	if (session.pending_open_reconcile || positions.some(position =>
		position?.pending_open_reconcile || position?.entry_fill_unconfirmed)) {
		return 'Entry pending. Check the fill and protective stop at the venue before retrying.';
	}
	return null;
}

export type DeskAction = 'Open' | 'Close' | 'Flip' | 'Partial close' | 'Target change' | 'Stop change'
	| 'Stop move' | 'Auto-management' | 'Ceiling';

export type PositionChange = Partial<Pick<PaperPosition, 'side' | 'stop_loss_price' | 'take_profit_price' | 'manual_pause'>>;

export function sameDeskSession(before: PaperTradingSession, after: PaperTradingSession): boolean {
	return !!after && before.id === after.id && before.symbol === after.symbol
		&& before.strategy_id === after.strategy_id && before.timeframe === after.timeframe
		&& before.compat_kind === after.compat_kind && before.account_scope === after.account_scope
		&& before.account_network === after.account_network;
}

export function actionWarning(
	action: DeskAction, before: PaperTradingSession, after: PaperTradingSession,
	expected?: PositionChange,
): string | null {
	const unknown = 'The action could not be confirmed. Refresh positions and verify the result before retrying.';
	if (!sameDeskSession(before, after)) return unknown;
	const warning = reconciliationWarning(after);
	if (warning) return warning;
	const original = before.position ?? before.positions?.[0];
	const current = after.position ?? after.positions?.[0];
	const matches = (position: PaperPosition | null | undefined) => position?.id === original?.id;
	const remaining = original?.id ? [after.position, ...(after.positions ?? [])].find(matches) : null;
	if (action === 'Close' && (!original?.id || after.position === undefined || remaining)) return unknown;
	if (action === 'Open' && (!current?.id || (expected?.side && current.side !== expected.side))) return unknown;
	if (action === 'Flip' && (!current?.id || !original?.id || remaining ||
		current.side !== (original.side === 'long' ? 'short' : 'long'))) return unknown;
	if (action === 'Stop change' || action === 'Stop move' || action === 'Target change' || action === 'Auto-management') {
		const key = action === 'Auto-management' ? 'manual_pause' : action === 'Target change' ? 'take_profit_price' : 'stop_loss_price';
		if (!remaining || expected?.[key] === undefined || remaining[key] !== expected[key]) return unknown;
	}
	if (action === 'Partial close') {
		const { requested_close_size: requested, closed_size: filled } = after;
		if (!requested || !filled || !Number.isFinite(requested) || !Number.isFinite(filled) || requested <= 0 || filled <= 0 || filled > requested) return unknown;
		if (filled < requested) return `Only ${filled} of ${requested} units closed. Check the remaining position before trading again.`;
		if (!remaining || !original || !(remaining.size > 0 && remaining.size < original.size)
			|| Math.abs(remaining.size + filled - original.size) > original.size * 1e-12) return unknown;
	}
	return null;
}
