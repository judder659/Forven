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

export function actionWarning(
	action: DeskAction, before: PaperTradingSession, after: PaperTradingSession,
): string | null {
	const unknown = 'The action could not be confirmed. Refresh positions and verify the result before retrying.';
	if (!after || after.id !== before.id || after.symbol !== before.symbol ||
		(before.strategy_id && before.strategy_id !== after.strategy_id) ||
		(before.account_scope && before.account_scope !== after.account_scope)) return unknown;
	const warning = reconciliationWarning(after);
	if (warning) return warning;
	const original = before.position ?? before.positions?.[0];
	const current = after.position ?? after.positions?.[0];
	const matches = (position: PaperPosition | null | undefined) => position?.id === original?.id;
	if (action === 'Close' && (!original?.id || after.position === undefined || matches(after.position) || after.positions?.some(matches))) {
		return unknown;
	}
	if (action === 'Open' && !current?.id) return unknown;
	if (action === 'Flip' && (!current?.id || !original?.id || matches(current) || current.side === original.side)) return unknown;
	if (action === 'Partial close') {
		const { requested_close_size: requested, closed_size: filled } = after;
		if (!requested || !filled || !Number.isFinite(requested) || !Number.isFinite(filled) || requested <= 0 || filled <= 0 || filled > requested) return unknown;
		if (filled < requested) return `Only ${filled} of ${requested} units closed. Check the remaining position before trading again.`;
	}
	return null;
}
