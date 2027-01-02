import { get, writable } from 'svelte/store';
import type { EmergencyHaltResponse, ForvenDashboardResponse, ForvenRiskStatus, SystemMode } from '$lib/api/forven';
import { liveNetwork } from '$lib/utils/liveDashboard';

export const modes = [
	{ value: 'manual', label: 'Manual', short: 'Manual' },
	{ value: 'semi_auto', label: 'Semi-automatic', short: 'Semi-auto' },
	{ value: 'auto', label: 'Auto', short: 'Auto' },
] as const;

export function systemModeDescription(mode: SystemMode): string {
	if (mode === 'manual') return 'Pause scheduled research, automatic scans and local stop checks. Open positions stay open. Check their protection before switching. You can still run tasks yourself.';
	if (mode === 'semi_auto') return 'Run scans and process ideas you submit. Agents will not generate new ideas on their own. Eligible live strategies can place orders within their limits.';
	return 'Allow agents to generate ideas within the daily budget and advance strategies through the pipeline. Live strategies and bots can place orders within their limits.';
}

type Dashboard = ForvenDashboardResponse | null;
type Risk = ForvenRiskStatus | null;

export function haltIdentity(dashboard: Dashboard, risk: Risk): string {
	return JSON.stringify([
		liveNetwork(dashboard), dashboard?.account?.account_scope,
		dashboard?.paused, dashboard?.paused_at, dashboard?.risk?.kill_switch_active,
		dashboard?.risk?.daily_loss_halt, dashboard?.recovery?.active, dashboard?.recovery?.requires_operator,
		risk?.system_paused, risk?.kill_switch_active, risk?.kill_switch_triggered_at, risk?.daily_loss_halt,
		risk?.recovery_active, risk?.recovery_requires_operator,
	]);
}

export type Review = {
	network: ReturnType<typeof liveNetwork>;
	accountScope?: string;
} & (
	{ kind: 'halt' }
	| { kind: 'reset'; identity: string }
	| { kind: 'mode'; current: SystemMode; changedAt: string | null; target: SystemMode }
);

export const operatorReview = writable<Review | null>(null);

export function reviewHalt(dashboard: Dashboard): void {
	if (get(operatorReview)) return;
	operatorReview.set({ kind: 'halt', network: liveNetwork(dashboard), accountScope: dashboard?.account?.account_scope ?? undefined });
}

export function reviewReset(dashboard: Dashboard, risk: Risk): void {
	if (get(operatorReview)) return;
	operatorReview.set({ kind: 'reset', network: liveNetwork(dashboard),
		accountScope: dashboard?.account?.account_scope ?? undefined, identity: haltIdentity(dashboard, risk) });
}

export function reviewMode(dashboard: Dashboard, target: SystemMode): void {
	const current = dashboard?.system_mode;
	if (get(operatorReview) || !current || current === target || !modes.some(mode => mode.value === current)) return;
	operatorReview.set({ kind: 'mode', network: liveNetwork(dashboard), accountScope: dashboard?.account?.account_scope ?? undefined,
		current, target, changedAt: dashboard?.system_mode_at ?? null });
}

export function describeHalt(result: EmergencyHaltResponse): { ok: boolean; message: string } {
	if(result.execution_owner==='pool') {
		const paused=result.system_paused===true?'Application paused.':'Application pause unconfirmed.';
		const request=result.request_stored===true?'The emergency request was recorded.':'Emergency delivery unconfirmed.';
		return {ok:false,message:paused+' '+request+' Pool exits remain unconfirmed. Use the operator console to verify reductions and check positions, orders and stops directly at the exchange.'};
	}
	const count = Array.isArray(result.closed) && result.closed.every(row =>
		typeof row?.coin === 'string' && row.coin.trim().length > 0 && Number.isFinite(row.size) && row.size > 0
		&& (row.side === 'buy' || row.side === 'sell')
	) ? result.closed.length : null;
	const missing = result.unconfirmed_count;
	const remaining = result.open_live_rows;
	const ok = result.ok === true && result.system_paused === true && count !== null
		&& missing === 0 && remaining === 0 && result.requires_reconciliation === false;
	if (missing == null || !Number.isSafeInteger(missing) || missing < 0 || typeof result.requires_reconciliation !== 'boolean' || count == null) {
		return { ok: false, message: 'Halt outcome unavailable. Check the pause and verify all positions and open orders at the venue before retrying.' };
	}
	const summary = [
		result.system_paused === true ? 'Trading paused.' : 'Trading pause unconfirmed.',
		`${count} confirmed close${count === 1 ? '' : 's'}.`,
		missing > 0 ? `${missing} check${missing === 1 ? '' : 's'} unconfirmed.` : '',
		remaining == null ? 'Open position count unavailable.' :
			remaining > 0 ? `${remaining} live trade${remaining === 1 ? '' : 's'} still open locally.` : '',
		ok ? 'Verify positions and open orders at the venue before resuming.' :
			'Verify every wallet and open order at the venue. Reconcile Live Trades before resuming.',
	];
	return { ok, message: summary.filter(Boolean).join(' ') };
}

export function readPositionCap(value: string): number | undefined {
	const text = value.trim();
	if (!/^(?:\d+(?:\.\d{0,2})?|\.\d{1,2})$/.test(text)) return undefined;
	const amount = Number(text);
	return amount >= 0.01 && Number.isSafeInteger(Math.round(amount * 100)) ? amount : undefined;
}
