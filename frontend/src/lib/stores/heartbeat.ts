import { get } from 'svelte/store';
import { refreshShellFleet, resetFleet } from './exposure';
import { getForvenRisk, getShellHeartbeat } from '$lib/api';
import type { SystemNavIndicator } from '$lib/api';
import {
	forvenDashboard,
	forvenRisk,
	forvenSentiment,
	forvenRegime,
	forvenOpenTrades,
	forvenScannerState,
	shellHealth,
} from '$lib/stores/forven';
import { navIndicators, setNavIndicators } from '$lib/stores/navMetrics';
import { loadSlaCensus } from '$lib/stores/dataManager';
import { buildDataNavIndicator } from '$lib/components/data-manager/health';
import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';

let controller: RealtimeRefreshController | null = null;
let fleetController: RealtimeRefreshController | null = null;

const EXPOSURE_EVENTS = [
	'strategy_transition',
	'strategy_promoted',
	'kill_switch_activated',
	'kill_switch_cleared',
	'risk_alert',
	'trade',
];

// Events that change a sidebar count: fills, approvals, risk and task state,
// and new actionable notifications (the Diagnostics badge). Routine info
// notifications (agent task completions, ~250 a day) do not.
const BADGE_EVENTS = [
	'task_queued',
	'task_status_changed',
	'task_completed',
	'task_failed',
	...EXPOSURE_EVENTS,
	'approval_created',
	'approval_resolved',
	'notification',
];

// A slow poll even while the WebSocket is up: counts with no event of their
// own (bots started elsewhere, data going stale, issues acknowledged in another
// tab) still settle within a minute. A read can involve venue reconciliation.
const HEARTBEAT_POLL_MS = 60_000;
const RECOVERY_CHECK_MS = 3500;
let heartbeatRead = 0;
let recoveryDelay = RECOVERY_CHECK_MS;
let recoveryTimer: ReturnType<typeof setTimeout> | null = null;

function cancelRecoveryCheck(): void {
	if (recoveryTimer !== null) clearTimeout(recoveryTimer);
	recoveryTimer = null;
}

// Startup recovery has no completion event. While it is checking, ask Risk
// for a change before the next minute poll. Polling the whole shell would
// repeatedly reconcile open trades with the venue during startup.
function watchRecovery(active: RealtimeRefreshController, read: number): void {
	const current = () => controller === active && read === heartbeatRead
		&& (typeof document === 'undefined' || !document.hidden);
	const checking = () => get(forvenDashboard)?.recovery?.status === 'checking'
		|| get(forvenRisk)?.recovery_status === 'checking';
	if (!current()) return;
	if (!checking()) {
		recoveryDelay = RECOVERY_CHECK_MS;
		return;
	}
	recoveryTimer = setTimeout(async () => {
		recoveryTimer = null;
		if (!current() || !checking()) return;
		// Preserve the backoff through a partial or failed shell response.
		recoveryDelay = Math.min(recoveryDelay * 2, 20_000);
		try {
			const risk = await getForvenRisk();
			if (!current() || !checking()) return;
			const status = risk?.recovery_status;
			if (typeof status !== 'string' || !status.trim()) {
				shellHealth.set('stale');
			} else if (status !== 'checking') {
				// Only the normal shell read can update the banner and its gates.
				active.trigger();
				return;
			}
		} catch {
			if (current() && checking()) shellHealth.set('stale');
		}
		watchRecovery(active, read);
	}, recoveryDelay);
}

/** The /data badge: live and paper series past their freshness allowance, from
 * the SLA census (cached for a minute; null until the census endpoint exists). */
async function dataNavIndicator(): Promise<SystemNavIndicator | null> {
	try {
		const census = await loadSlaCensus({ maxAgeMs: 60_000 });
		return census ? buildDataNavIndicator(census) : null;
	} catch {
		return null;
	}
}

async function refreshHeartbeat(): Promise<void> {
	const active = controller;
	cancelRecoveryCheck();
	const initial = {
		dashboard: get(forvenDashboard), risk: get(forvenRisk), trades: get(forvenOpenTrades),
		sentiment: get(forvenSentiment), regime: get(forvenRegime), scanner: get(forvenScannerState),
	};
	const read = ++heartbeatRead;
	void dataNavIndicator().then(indicator => {
		if (indicator && active === controller && read === heartbeatRead) {
			setNavIndicators({ ...get(navIndicators), '/data': indicator });
		}
	});
	try {
		const heartbeat = await getShellHeartbeat();
		if (active !== controller) return;
		// A page can refresh any section directly while this request is in flight.
		if (heartbeat.dashboard && initial.dashboard === get(forvenDashboard)) forvenDashboard.set(heartbeat.dashboard);
		if (heartbeat.risk && initial.risk === get(forvenRisk)) forvenRisk.set(heartbeat.risk);
		if (heartbeat.sentiment && initial.sentiment === get(forvenSentiment)) forvenSentiment.set(heartbeat.sentiment);
		if (heartbeat.regime && initial.regime === get(forvenRegime)) forvenRegime.set(heartbeat.regime);
		if (heartbeat.scanner_state && initial.scanner === get(forvenScannerState)) forvenScannerState.set(heartbeat.scanner_state);
		const known = Array.isArray(heartbeat.open_trades)
			&& heartbeat.open_trades.every(row => row && typeof row === 'object' && !Array.isArray(row));
		const indicators = { ...heartbeat.nav_indicators };
		if (known && heartbeat.open_trades && initial.trades === get(forvenOpenTrades)) {
			forvenOpenTrades.set(heartbeat.open_trades);
		} else {
			delete indicators['/paper-trades'];
			delete indicators['/live-trades'];
		}
		setNavIndicators({ ...get(navIndicators), ...indicators });
		shellHealth.set(heartbeat.dashboard && heartbeat.risk && known && !heartbeat.unavailable?.length
			? 'ready' : 'stale');
	} catch {
		if (active === controller) shellHealth.set('stale');
	} finally {
		if (active) watchRecovery(active, read);
	}
}

export function startHeartbeat(): void {
	if (controller) return;
	controller = createRealtimeRefresh(refreshHeartbeat, {
		fallbackMs: HEARTBEAT_POLL_MS,
		pollWhenWsOfflineOnly: false,
		wsDebounceMs: 1_250,
		wsEvents: BADGE_EVENTS,
		wsFilter: (detail) => detail.type !== 'notification' || Boolean((detail.data as { actionable?: unknown } | undefined)?.actionable),
	});
	// Keep the full fleet read independent of badge traffic and serialize its
	// refreshes so a trade event during a slow read gets a follow-up snapshot.
	const fleet = createRealtimeRefresh(() => refreshShellFleet(() => fleet === fleetController), {
		fallbackMs: HEARTBEAT_POLL_MS,
		pollWhenWsOfflineOnly: false,
		wsDebounceMs: 1_250,
		wsEvents: EXPOSURE_EVENTS,
	});
	fleetController = fleet;
	fleet.start();
	controller.start();
}

export function stopHeartbeat(): void {
	cancelRecoveryCheck();
	recoveryDelay = RECOVERY_CHECK_MS;
	controller?.stop();
	controller = null;
	fleetController?.stop();
	fleetController = null;
	resetFleet();
	shellHealth.set('checking');
}

/** Debounced immediate refresh — call after actions that change badge counts
 *  (e.g. acknowledging notifications) so the sidebar reflects it right away. */
export function triggerHeartbeat(): void {
	controller?.trigger();
	fleetController?.trigger();
}
