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
		getWalletPnl,
	} from '$lib/api/dashboard';
	import type {
		DashboardFunnelStage,
		LiveFleet,
		PaperSummary,
		SchedulerJobSummary,
		TaskHealth,
		WalletPnl,
	} from '$lib/api/dashboard';
	import { dashboardExposure, exposure, publishFleet } from '$lib/stores/exposure';
	import { forvenDashboard, forvenOpenTrades, forvenRisk } from '$lib/stores/forven';
	import { forvenLivePrices, forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { navIndicators } from '$lib/stores/navMetrics';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { resumeBacktestHref } from '$lib/utils/manualSession';
	import { buildAttentionItems, dashboardMarks, formatAge, isLiveTrade, walletWindow, type PnlRange } from '$lib/utils/liveDashboard';
	import AgentProviderBanner from '$lib/components/AgentProviderBanner.svelte';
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

	export let data: { fleet: LiveFleet | null | Promise<LiveFleet | null> };

	let fleet: LiveFleet | null = data.fleet instanceof Promise ? null : data.fleet;
	let equityHistory: ForvenEquityHistory | null = null;
	let pnlRange: PnlRange = '30d';
	let walletReport: WalletPnl | null = null;
	let showCloses = false;
	let loadingScope: string | null = null;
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
	let resumeManual: string | null = null;
	let missing: string[] = [];
	let refreshing = false;
	let hasFunnel = false;
	let completed = false;
	let disposed = false;
	const primary = ['account', 'risk', 'positions', 'strategies'];
	let waiting = [...primary];

	// Venue history can take several seconds. Keep account and risk polling independent.
	async function refreshWallet(scope: string) {
		if (loadingScope === scope) return;
		loadingScope = scope;
		try {
			const report = await getWalletPnl();
			if (!disposed && loadingScope === scope) walletReport = report?.account_scope === scope ? report : null;
		} catch {
			if (!disposed && loadingScope === scope) walletReport = null;
		} finally {
			if (loadingScope === scope) loadingScope = null;
		}
	}

	// Update independent panels as each read settles. A response from a page we
	// have left must not overwrite a newer heartbeat in the shared stores.
	async function read<T>(label: string, request: Promise<T>, apply: (value: NonNullable<T>) => void) {
		try {
			const value = await request;
			if (disposed) return;
			if (value == null) throw new Error('Missing dashboard data');
			apply(value);
			if (missing.includes(label)) missing = missing.filter(item => item !== label);
		} catch {
			if (!disposed && label === 'strategies') publishFleet(null);
			if (!disposed && !missing.includes(label)) missing = [...missing, label];
		} finally {
			if (!disposed && waiting.includes(label)) waiting = waiting.filter(item => item !== label);
		}
	}

	async function refresh(): Promise<void> {
		if (refreshing || disposed) return;
		refreshing = true;
		const initial = { account: $forvenDashboard, risk: $forvenRisk, trades: $forvenOpenTrades };
		const fleetRead = useInitialFleet ? Promise.resolve(data.fleet) : getLiveFleet();
		useInitialFleet = false;
		await Promise.all([
			read('account', getForvenDashboard(), value => {
				if ($forvenDashboard === initial.account) forvenDashboard.set(value);
			}),
			read('risk', getForvenRisk(), value => {
				if ($forvenRisk === initial.risk) forvenRisk.set(value);
			}),
			read('positions', getForvenOpenTrades(), value => {
				if (!Array.isArray(value)) throw new Error('Missing open positions');
				if ($forvenOpenTrades === initial.trades) forvenOpenTrades.set(value);
			}),
			read('strategies', fleetRead, value => {
				if (!Array.isArray(value.strategies)) throw new Error('Missing live strategies');
				fleet = value;
				publishFleet(value);
			}),
			read('equity history', getForvenEquityHistory(), value => equityHistory = value),
			read('schedules', getSchedulerJobs(), value => schedulerJobs = value),
			read('paper', getPaperSummary(false), value => paper = value),
			read('pipeline', getDashboardFunnel(), value => {
				hasFunnel = true;
				funnel = value;
			}),
			read('health', getTaskHealth(), value => health = value),
		]);
		if (disposed) return;
		refreshing = false;
		const account = $forvenDashboard?.account;
		if (hasLive && !missing.includes('account') && account?.source === 'exchange'
			&& !account.degraded && account.account_scope) void refreshWallet(account.account_scope);
		else walletReport = null;
		completed = true;
		healthUnreachable = missing.includes('health');
		if (!missing.length) refreshedAt = Date.now();
	}

	$: dashboard = missing.includes('account') ? null : $forvenDashboard;
	$: risk = missing.includes('risk') ? null : $forvenRisk;
	$: currentFleet = missing.includes('strategies') ? null : fleet;
	$: wallet = walletWindow(walletReport, dashboard?.account, pnlRange, now);
	$: positionsKnown = !waiting.includes('positions') && !missing.includes('positions');
	$: liveTrades = $forvenOpenTrades.filter(isLiveTrade);
	$: prices = dashboardMarks(dashboard, $forvenLivePrices, $forvenWsConnected, now);
	$: dashboardExposure.set(waiting.length ? 'checking' : missing.some(label => primary.includes(label)) ? 'stale' : 'ready');
	$: hasLive = !$exposure.paperOnly;
	$: attention = buildAttentionItems({
		dashboard,
		risk,
		fleet,
		schedulerJobs,
		pendingApprovals: $navIndicators['/agents']?.count ?? 0,
		now,
	});

	onMount(() => {
		resumeManual = resumeBacktestHref();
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
		disposed = true;
		dashboardExposure.set(null);
		realtime?.stop();
		realtime = null;
		if (clock) clearInterval(clock);
	});

	let view = 'Positions';
	$: views = ['Positions', 'Strategies', ...(fleet ? ['Fills'] : []), ...(risk?.portfolio_budget_live ? ['Wallets'] : []), 'Operations'];
	$: if (!views.includes(view)) view = 'Positions';
</script>

<svelte:head>
	<title>Dashboard | Forven</title>
	<meta
		name="description"
		content="Live trading first: account, positions, live strategy health, realized P&L, and what needs attention."
	/>
</svelte:head>

<div class="flex h-full min-h-0 flex-col overflow-hidden bg-sc-bg">
	<div class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden p-4 sm:p-7 xl:p-9">
		<div class="mx-auto max-w-[1180px] space-y-5">
			<CriticalAlertsBanner />

			<div class="flex flex-wrap items-center gap-3">
				<h1 class="text-2xl font-semibold tracking-tight text-sc-ink">Dashboard</h1>
				<span class="text-xs text-sc-ink3">
					{missing.length ? 'Partial update' : refreshedAt ? `updated ${formatAge(new Date(refreshedAt).toISOString(), now)} ago` : 'loading…'}
				</span>
				<div class="sm:ml-auto">
					<LiveStatusBar {dashboard} {risk} {fleet} {now} />
				</div>
				{#if hasLive && !$exposure.checking}
					<a href="/live-trades" class="terminal-button">View live trades →</a>
				{/if}
			</div>

			{#if missing.length}
				<div class="border border-amber-800 p-3 text-sm text-amber-200" role="status">
					Unavailable: {missing.join(', ')}. {refreshedAt ? 'Last full update ' + new Date(refreshedAt).toLocaleTimeString() + '. Older values may still be shown.' : 'Waiting for verified data.'}
					<button class="underline" disabled={refreshing} on:click={refresh}>Retry</button>
				</div>
			{/if}

			{#if $exposure.checking}
				<section role="status" class="rounded-lg border border-sc-line bg-sc-panel p-5 text-sm text-sc-ink2">
					Checking account and open positions…
				</section>
				<AttentionPanel items={attention} incomplete={!!missing.length} />
			{:else if hasLive}
				<AccountTiles {dashboard} {risk} fleet={currentFleet} {now} {pnlRange} wallet={showCloses ? null : wallet}>
					{#if wallet || (equityHistory && !missing.includes('equity history'))}
						<LivePnlPanel history={missing.includes('equity history') ? null : equityHistory} {wallet}
							fleet={currentFleet} bind:range={pnlRange} bind:showCloses />
					{:else}
						<p class="terminal-card grid min-h-24 place-items-center text-sm text-sc-ink3">
							{completed ? 'Performance history unavailable' : 'Loading performance…'}
						</p>
					{/if}
				</AccountTiles>
				<AttentionPanel items={attention} incomplete={!completed || !!missing.length} />
				{#if missing.includes('strategies') && !fleet}
					<p class="text-sm text-amber-300">Live strategy data is unavailable right now. Retrying.</p>
				{/if}
				<div role="group" aria-label="Dashboard view" class="flex flex-wrap gap-x-5 border-b border-sc-line">
					{#each views as name}
						<button type="button" aria-pressed={view === name} on:click={() => view = name}
							class="border-b-2 py-2.5 text-sm font-medium {view === name ? 'border-sc-accent text-sc-accent' : 'border-transparent text-sc-ink3 hover:text-sc-ink'}">
							{name}
						</button>
					{/each}
				</div>
				<div hidden={view !== 'Positions'}>
					{#if positionsKnown}
						<LivePositions
							trades={liveTrades}
							{prices}
							budgetPositions={risk?.portfolio_budget_live?.positions ?? []}
							{now}
						/>
					{:else}
						<p class="text-sm">Position status {completed ? 'unavailable' : 'loading…'}</p>
					{/if}
				</div>
				<div hidden={view !== 'Strategies'}>
					{#if !waiting.includes('strategies') && fleet}
						<LiveStrategiesTable
							strategies={fleet?.strategies ?? []}
							sizing={risk?.portfolio_budget_live?.strategy_sizing ?? []}
							liveBotsArmed={fleet?.live_bots_armed ?? 0}
							{now}
						/>
					{/if}
				</div>
				<div hidden={view !== 'Fills'}>
					{#if fleet}<RecentFills fills={fleet.recent_fills ?? []} {now} />{/if}
				</div>
				<div hidden={view !== 'Wallets'}>
					{#if risk?.portfolio_budget_live}<WalletCapacity budget={risk?.portfolio_budget_live ?? null} capacity={fleet?.capacity ?? null} />{/if}
				</div>
			{:else}
				<div class="grid gap-4 lg:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
					<section class="rounded-lg border border-sc-line bg-sc-panel p-6" data-testid="no-live">
						<h2 class="text-xl font-semibold">{paper?.totals.session_count ? 'Review your paper strategies' : resumeManual ? 'Resume your manual backtest' : 'Start with a simulated backtest'}</h2>
						<p class="mt-2 max-w-prose text-sm leading-relaxed text-sc-ink2">
							{paper?.totals.session_count ? 'Check open positions and recent decisions before changing a strategy.' : resumeManual ? 'Return to your test settings and recent results.' : 'Try a built-in strategy on three months of hourly BTC data. Check the data, run the test and review the results. No AI provider or exchange account is required.'}
						</p>
						<div class="mt-5 flex flex-wrap items-center gap-3">
							{#if paper?.totals.session_count}<a href="/paper-trades" class="terminal-button-primary">Review paper trades →</a>{/if}
							<a href={resumeManual ?? '/backtest/new?example=1'}
								class={paper?.totals.session_count ? 'terminal-button' : 'terminal-button-primary'}>
								{resumeManual ? 'Resume backtest →' : 'Try an example →'}
							</a>
							<a href="/lab/backtests" class="text-sc-accent hover:underline">Backtest history</a>
						</div>
					</section>
					<AttentionPanel items={attention} incomplete={!completed || !!missing.length} />
				</div>
			{/if}

			{#if !$exposure.checking}<AgentProviderBanner />{/if}

			<div hidden={view !== 'Operations' && hasLive}>
				<OpsFooter {hasFunnel} {paper} {funnel} {health} {healthUnreachable} />
			</div>
		</div>
	</div>
</div>
