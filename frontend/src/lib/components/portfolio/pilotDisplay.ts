import type { PilotView, LiveChoice, LiveStrategy, LiveCoin } from '$lib/api/pool';
import { units, usd } from './display';
import { reasonText } from './poolDisplay';

const messages: Record<string,string> = {
	connecting: 'Checking the signed account report…',
	status_not_received: 'Waiting for the first signed account report.',
	signed_status_required: 'The shared pool has no verified status source. Check the observer and deployment settings.',
	display_scope_mismatch: 'The account, network or approved release changed. Verify the current deployment before reloading.',
	display_expired: 'The signed account report expired. Verify positions and stops directly at the exchange.',
	status_unverified: 'Current status could not be verified. Check the operator connection and observer.',
	unsupported_service_host: 'Signed account reports require a POSIX host. Check the report on the operator host.',
	invalid_allocation_mode: 'The configured execution mode is unknown. Check the operator settings.',
	watchdog_required:'The independent watchdog has no current all-clear. Check the signed alert on the monitoring host.',
	lease_required: 'The signer has no current exclusive lease.',
	account_observation_stale: 'Account reconciliation is overdue. Verify the exchange before acting.',
	stream_reconciliation_required: 'The market or account stream needs a fresh reconciliation.',
	market_stream_gap: 'Market data was interrupted. Review missed strategy exits and verify the account.',
	emergency_requested:'Emergency request received. Confirm exchange positions and stops. Use the operator console for any remaining reductions and recovery.',
	local_interlock: 'A local emergency control is active.',
	controls_stale: 'The account safety checks need a fresh reading.',
	mandate_not_armed: 'The operator has not armed this release.',
	approval_expired: 'The entry approval is outside its permitted time window.',
	protection_unknown: 'Stop coverage is unconfirmed. Verify the exchange immediately.',
	exit_due: 'One or more strategy exits still need settlement.',
	entries_paused: 'New strategy entries are paused.',
	awaiting_order_proof: 'An exchange action is awaiting confirmation. Avoid sending it again.',
	execution_unresolved: 'The exchange outcome is unresolved. Check the order and fill history.',
	signature_withheld: 'The last attempt was withheld before transmission. Review the safety hold.',
	delivery_unknown: 'The exchange response was lost. Check the order and fills before taking action.',
	protection_request_reserve: 'API capacity is being reserved for protection and exits.',
	qualification_required: 'Waiting for verified paper history.',
	scanner_incomplete:'One or more strategy readings are missing or stale. Check the scanner and any open strategy exits.',
	scanner_receipt_invalid: 'The scanner report was invalid or expired.',
	minimum_exit: 'The remaining exit is below the approved minimum.',
	consent_changed: 'The new signal exceeded or changed the reviewed terms.',
	release_missing: 'No active trading mandate.',
	release_changed: 'The installed mandate and the running release differ.',
	tighter_risk_settings: 'A saved account limit is tighter than the approved policy. Review the limits before allowing new entries.',
	position_ceiling: 'A saved strategy ceiling conflicts with the approved maximum. Review the strategy allocation.',
	legacy_trade_present: 'The existing trading desk still reports an unresolved position.',
	wallet_unverified: 'Wallet changes need an independent reconciliation. New entries and trial credit are frozen.',
	cash_sequence_unresolved: 'A transfer overlapped another account event. Reconstruct the balance sequence before trading.',
	cash_valuation_required: 'Capital moved while positions were open. Reconcile the transfer and account value before trading.',
	unexplained_cash: 'The balance change does not match the recorded cash flows. Check the exchange statement.',
	opening_mark_missing: 'The start-of-day balance could not be verified. Reconcile the missing interval.',
	funding_pending: 'Waiting for funding evidence on offsetting positions. New entries are held.',
	offset_funding_unverified: 'An offsetting pair is missing its hourly settlement. Review the funding evidence.',
	funding_proof_invalid: 'The hourly funding record could not be verified.',
	late_funding_review: 'A funding correction changed a completed trade. Review the strategy record.',
	funding_position_mismatch: 'A funding transfer did not match the position.',
	authority_withdrawn: 'An approval or safety condition changed.',
	scan_expired: 'The strategy reading expired before use.',
};
// Preserve sub-cent settlement amounts without another conversion to floating point.
export const dollars = (value:string) => (value.startsWith('-') ? '−$' : '$')+value.replace(/^-/,'');
export const explain = (code:string) => messages[code] ?? reasonText(code);
export const fraction = (n:string | null) => n===null?'Unknown':Number((Number(n)*100).toFixed(3))+'%';
export const position = (n:string | null) =>
	n===null?'Unknown':Number(n)===0?'Flat':(Number(n)>0?'Long ':'Short ')+units(n.replace(/^-/,''));
export const posture:Record<PilotView['state'],string>={
	running:'Running', paused:'Paused', reduce_only:'Reduce only', flatten:'Flattening', halted:'Halted'
};
export const stages:Record<LiveStrategy['stage'],string>={
	paper:'Paper',select:'Awaiting a valid size',trial:'Reduced trial',exception:'One-cycle consent',
	verified:'Verification passed',normal:'Normal size'
};
export function urgent(v:PilotView) {
	return !!v.incident || v.state==='halted' || v.state==='flatten' || !v.connected
		|| v.blockers.some(k=>['account_observation_stale','protection_unknown','lease_required','execution_unresolved','watchdog_required','watchdog_regression','wallet_unverified','unexplained_cash'].includes(k))
		|| v.markets.some(m=>!m.covered || m.deadline_ms!==null);
}
export function protection(c:LiveCoin) {
	if (!c.covered || c.venue===null || c.deadline_ms!==null) return 'Coverage unconfirmed';
	if (!Number(c.venue)) return Number(c.long)||Number(c.short)?'Virtual exits monitored separately':'No open exposure';
	return c.stop ? 'Stop confirmed at '+usd(c.stop) : 'Stop unconfirmed';
}
export function nextAction(d:LiveChoice,s:LiveStrategy|undefined) {
	if (d.reasons.includes('normal_only') && d.fit==='normal_only') {
		if (s?.consent_until_ms) return s.consent_used ?
			'One-cycle consent used. A second trade requires new authority.' :
			'One cycle has been approved. A new signal must still pass every check.';
		const advice='The reduced trial is too small. Keep paper trading or add funds.';
		return s?.reviewed ? advice+' The operator may approve one normal-size cycle for this strategy. It would skip the reduced trial.' : advice;
	}
	if (d.fit==='neither') return 'Keep paper trading. Even the normal size fails a check. No exception is available.';
	if (d.decision==='accepted') return 'Selected for an order check. Confirm execution in the position and fill records.';
	return d.reasons.map(explain).join(' · ') || 'The decision needs more evidence.';
}
