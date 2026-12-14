<script lang="ts">
	/**
	 * Live-first dashboard: is real money trading safely, what is it doing, are
	 * the live strategies actually firing, and what needs the operator. Paper,
	 * pipeline and system health get one line each at the bottom.
	 *
	 * Account, risk and open trades live in the shared stores the header
	 * heartbeat also fills; this page refreshes them on its own cadence so the
	 * numbers never wait on a quiet websocket.
	 */
	import { onDestroy, onMount } from 'svelte';
	import {
		getForvenDashboard,
		getForvenEquityHistory,
		getForvenOpenTrades,
		getForvenRisk,
	} from '$lib/api';
	import type { ForvenEquityHistory } from '$lib/api';
	import {
		getDashboardFunnel,
		getLiveFleet,
		getPaperSummary,
		getSchedulerJobs,
		getTaskHealth,
	} from '$lib/api/dashboard';
	import type {
		DashboardFunnelStage,
		LiveFleet,
		PaperSummary,
		SchedulerJobSummary,
		TaskHealth,
	} from '$lib/api/dashboard';
	import { forvenDashboard, forvenOpenTrades, forvenRisk } from '$lib/stores/forven';
	import { forvenLivePrices } from '$lib/stores/forvenWebSocket';
	import { navIndicators } from '$lib/stores/navMetrics';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { buildAttentionItems, formatAge, isLiveTrade } from '$lib/utils/liveDashboard';
	import CriticalAlertsBanner from '$lib/components/dashboard/CriticalAlertsBanner.svelte';
	import LiveStatusBar from '$lib/components/dashboard/LiveStatusBar.svelte';
	import AccountTiles from '$lib/components/dashboard/AccountTiles.svelte';
	import LivePositions from '$lib/components/dashboard/LivePositions.svelte';
	import AttentionPanel from '$lib/components/dashboard/AttentionPanel.svelte';
	import LiveStrategiesTable from '$lib/components/dashboard/LiveStrategiesTable.svelte';
	import LivePnlPanel from '$lib/components/dashboard/LivePnlPanel.svelte';
	import RecentFills from '$lib/components/dashboard/RecentFills.svelte';
	import WalletCapacity from '$lib/components/dashboard/WalletCapacity.svelte';
	import OpsFooter from '$lib/components/dashboard/OpsFooter.svelte';

	export let data: { fleet: LiveFleet | null };

	let fleet: LiveFleet | null = data.fleet;
	let fleetUnavailable = false;
	let equityHistory: ForvenEquityHistory | null = null;
	let schedulerJobs: SchedulerJobSummary[] = [];
	let paper: PaperSummary | null = null;
	let funnel: DashboardFunnelStage[] = [];
	let health: TaskHealth | null = null;
	let healthUnreachable = false;
	let refreshedAt: number | null = null;
	let now = Date.now();
	let realtime: RealtimeRefreshController | null = null;
	let clock: ReturnType<typeof setInterval> | null = null;

	let useInitialFleet = true;
	let resumeManual = false;
	let missing: string[] = [];
	let refreshing = false;
	let positionsKnown = false;
	let hasFunnel = false;
	let completed = false;
	async function refresh(): Promise<void> {
		if (refreshing) return;
		refreshing = true;
		const [dash, risk, open, fleetResult, equity, jobs, paperResult, funnelResult, healthResult] =
			await Promise.allSettled([
				getForvenDashboard(),
				getForvenRisk(),
				getForvenOpenTrades(),
				useInitialFleet
					? (data.fleet ? Promise.resolve(data.fleet) : Promise.reject(new Error('Fleet unavailable')))
					: getLiveFleet(),
				getForvenEquityHistory(),
				getSchedulerJobs(),
				getPaperSummary(false),
				getDashboardFunnel(),
				getTaskHealth(),
			]);
		useInitialFleet = false;
		refreshing = false;
		completed = true;
		const labels = ['account', 'risk', 'positions', 'strategies', 'equity history', 'schedules', 'paper', 'pipeline', 'health'];
		missing = [dash, risk, open, fleetResult, equity, jobs, paperResult, funnelResult, healthResult]
			.flatMap((result, i) => result.status === 'rejected' || result.value == null ? [labels[i]] : []);
		if (open.status === 'fulfilled' && Array.isArray(open.value)) positionsKnown = true;
		if (funnelResult.status === 'fulfilled') hasFunnel = true;
		if (dash.status === 'fulfilled' && dash.value) forvenDashboard.set(dash.value);
		if (risk.status === 'fulfilled' && risk.value) forvenRisk.set(risk.value);
		if (open.status === 'fulfilled' && Array.isArray(open.value)) forvenOpenTrades.set(open.value);
		// Keep the last good fleet on screen through a transient miss.
		if (fleetResult.status === 'fulfilled') fleet = fleetResult.value;
		fleetUnavailable = fleetResult.status === 'rejected' && fleet === null;
		if (equity.status === 'fulfilled') equityHistory = equity.value;
		if (jobs.status === 'fulfilled') schedulerJobs = jobs.value;
		if (paperResult.status === 'fulfilled') paper = paperResult.value;
		if (funnelResult.status === 'fulfilled') funnel = funnelResult.value;
		if (healthResult.status === 'fulfilled') health = healthResult.value;
		healthUnreachable = healthResult.status === 'rejected';
		if (!missing.length) refreshedAt = Date.now();
	}

	$: dashboard = $forvenDashboard;
	$: risk = $forvenRisk;
	$: liveTrades = $forvenOpenTrades.filter(isLiveTrade);
	$: prices = { ...(dashboard?.prices ?? {}), ...$forvenLivePrices };
	// null = unknown (e.g. an older backend without the live counts): never claim
	// "paper only" without evidence.
	$: armedCount = fleet
		? fleet.strategies.length + fleet.live_bots_armed
		: typeof dashboard?.live_strategy_count === 'number' && typeof dashboard.live_bot_count === 'number'
			? dashboard.live_strategy_count + dashboard.live_bot_count
			: null;
	$: hasLive = armedCount === null || armedCount > 0 || liveTrades.length > 0;
	$: attention = buildAttentionItems({
		dashboard,
		risk,
		fleet,
		schedulerJobs,
		pendingApprovals: $navIndicators['/agents']?.count ?? 0,
		now,
	});

	onMount(() => {
		try {
			resumeManual = !!sessionStorage.getItem('forven.manualBacktest.draft.v1')
				|| !!sessionStorage.getItem('forven.manualBacktest.viewed.v1');
		} catch { /* Session storage is optional. */ }
		void refresh();
		realtime = createRealtimeRefresh(refresh, {
			seeded: true, fallbackMs: 30_000,
			wsDebounceMs: 2_000,
			wsEvents: ['trade', 'kill_switch_activated', 'kill_switch_cleared', 'strategy_promoted', 'strategy_transition', 'risk_alert'],
			pollWhenWsOfflineOnly: false,
		});
		realtime.start();
		clock = setInterval(() => (now = Date.now()), 5_000);
	});

	onDestroy(() => {
		realtime?.stop();
		realtime = null;
		if (clock) clearInterval(clock);
	});
</script>

<svelte:head>
	<title>Dashboard | Forven</title>
	<meta
		name="description"
		content="Live trading first: account, positions, live strategy health, realized P&L, and what needs attention."
	/>
</svelte:head>

<div class="flex h-full min-h-0 flex-col overflow-hidden bg-sc-bg">
	<div class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden px-4 py-4">
		<div class="mx-auto max-w-[1600px] space-y-3">
			<CriticalAlertsBanner />

			<div class="flex items-baseline justify-between">
				<h1 class="text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">Dashboard</h1>
				<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
					{missing.length ? 'Partial update' : refreshedAt ? `updated ${formatAge(new Date(refreshedAt).toISOString(), now)} ago` : 'loading…'}
				</span>
			</div>

			 {#if missing.length}
				<div class="border border-amber-800 p-3 text-sm text-amber-200" role="status">
					Unavailable: {missing.join(', ')}. {refreshedAt ? 'Last full update ' + new Date(refreshedAt).toLocaleTimeString() + '. Older values may still be shown.' : 'Waiting for verified data.'}
					<button class="underline" disabled={refreshing} on:click={refresh}>Retry</button>
				</div>
			{/if}
			<LiveStatusBar dashboard={missing.includes('account') ? null : dashboard} risk={missing.includes('risk') ? null : risk} {fleet} {now} />

			{#if hasLive || missing.some(key => ['account','positions','strategies'].includes(key))}
				<AccountTiles dashboard={missing.includes('account') ? null : dashboard}
					risk={missing.includes('risk') ? null : risk} {fleet} {now} />

				<div class="grid gap-3 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
					{#if positionsKnown && !missing.includes('positions')}
					<LivePositions
						trades={liveTrades}
						{prices}
						budgetPositions={risk?.portfolio_budget_live?.positions ?? []}
						{now}
					/>
					{:else}<p class="text-sm">Position status {completed ? 'unavailable' : 'loading…'}</p>{/if}
					<AttentionPanel items={attention} incomplete={!completed || !!missing.length} />
				</div>

				{#if fleetUnavailable}
					<div class="border border-amber-900 bg-amber-500/5 px-3 py-2 text-xs text-amber-300">
						Live strategy data is unavailable right now. Retrying.
					</div>
				{:else}
					<LiveStrategiesTable
						strategies={fleet?.strategies ?? []}
						sizing={risk?.portfolio_budget_live?.strategy_sizing ?? []}
						liveBotsArmed={fleet?.live_bots_armed ?? 0}
						{now}
					/>
				{/if}

				<div class="grid gap-3 xl:grid-cols-2">
					{#if equityHistory}<LivePnlPanel history={equityHistory} />{/if}
					{#if fleet}<RecentFills fills={fleet.recent_fills ?? []} {now} />{/if}
				</div>

				{#if risk?.portfolio_budget_live}<WalletCapacity budget={risk?.portfolio_budget_live ?? null} capacity={fleet?.capacity ?? null} />{/if}
			{:else}
				<div class="grid gap-3 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
					<div class="rounded-md border border-sc-line bg-sc-panel px-4 py-5 text-xs text-sc-ink2" data-testid="no-live">
						<div class="text-sm font-bold text-sc-ink">{paper?.totals.session_count ? 'Review your paper strategies' : resumeManual ? 'Resume your manual backtest' : 'Start with a simulated backtest'}</div>
						<p class="mt-2 max-w-prose">
							{paper?.totals.session_count ? 'Open a strategy to review its positions and recent decisions.' : resumeManual ? 'Return to your test settings and recent runs.' : 'Choose a built-in example and check its market data. No AI provider or exchange account is required.'}
						</p>
						<div class="mt-3 flex flex-wrap gap-3 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em]">
							{#if resumeManual}<a href="/backtest/new?resume=1" class="text-sc-ink underline">Resume backtest →</a>
							{:else}<a href="/backtest/new?example=1" class="text-sc-ink underline">Try an example →</a>{/if}
							<a href="/lab/backtests" class="underline">Backtest history →</a>
							<a href="/paper-trades" class="text-sc-ink2 hover:text-sc-ink">Paper trades →</a>
							<a href="/agents#decisions" class="text-sc-ink2 hover:text-sc-ink">Waiting for you →</a>
						</div>
					</div>
					<AttentionPanel items={attention} incomplete={!completed || !!missing.length} />
				</div>
			{/if}

			<OpsFooter {hasFunnel} {paper} {funnel} {health} {healthUnreachable} />
		</div>
	</div>
</div>
