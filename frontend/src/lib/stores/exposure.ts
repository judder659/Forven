import { derived, get, readable, writable } from 'svelte/store';
import { getLiveFleet, type LiveFleet } from '$lib/api/dashboard';
import { liveActivity, liveNetwork } from '$lib/utils/liveDashboard';
import { parseUtc } from '$lib/utils/forge/time';
import { forvenDashboard, forvenRisk, forvenOpenTrades, shellHealth } from './forven';

type State = 'checking' | 'ready' | 'stale';
const fleet = writable<{ value: LiveFleet | null; state: State }>({ value: null, state: 'checking' });

// While Dashboard is mounted it owns the faster fleet refresh and reports
// whether its four primary reads completed. Elsewhere the shell owns it.
export const dashboardExposure = writable<State | null>(null);

export function resetFleet(): void {
	fleet.set({ value: null, state: 'checking' });
}

export function publishFleet(value: LiveFleet | null): void {
	fleet.update(last => Array.isArray(value?.strategies)
		? { value, state: 'ready' } : { value: last.value, state: 'stale' });
}

export async function refreshShellFleet(current: () => boolean): Promise<void> {
	if (get(dashboardExposure)) return;
	const initial = get(fleet);
	const value = await getLiveFleet().catch(() => null);
	if (current() && !get(dashboardExposure) && initial === get(fleet)) publishFleet(value);
}

const clock = readable(Date.now(), set => {
	set(Date.now());
	const timer = setInterval(() => set(Date.now()), 5_000);
	return () => clearInterval(timer);
});

export const exposure = derived(
	[forvenDashboard, forvenRisk, forvenOpenTrades, fleet, dashboardExposure, shellHealth, clock],
	([dashboard, risk, trades, report, page, shell, now]) => {
		const activity = liveActivity(dashboard, risk, trades, report.value);
		const generated = parseUtc(report.value?.generated_at);
		// Allow one missed minute poll. An expired read can still warn about
		// positive exposure, but can never establish an idle account.
		const expired = generated === null || now - generated > 120_000 || generated - now > 10_000;
		const checking = page === 'checking' || shell === 'checking' || report.state === 'checking';
		const current = !checking && (page ?? shell) === 'ready' && shell !== 'stale' && report.state === 'ready' && !expired;
		return {
			...activity, checking, current,
			network: liveNetwork(dashboard),
			mode: dashboard?.execution_mode,
			paperOnly: current && activity.paperOnly,
			liveIdle: current && activity.liveIdle,
		};
	},
);
