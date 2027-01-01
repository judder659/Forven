<script lang="ts">
	/**
	 * Live-first dashboard: is real money trading safely, what is it doing, are
	 * the live strategies actually firing, and what needs the operator. Paper,
	 * pipeline and system health stay separate from real balances.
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
	import { ApiError } from '$lib/api/core';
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
	import { pilot } from '$lib/stores/pilot';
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
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import PaperOverview from '$lib/components/dashboard/PaperOverview.svelte';
	import WorkspaceActivity from '$lib/components/dashboard/WorkspaceActivity.svelte';
	import OpsFooter from '$lib/components/dashboard/OpsFooter.svelte';
	import PilotPanel from '$lib/components/portfolio/PilotPanel.svelte';

	export let data: { fleet: LiveFleet | null | Promise<LiveFleet | null> };

	let fleet: LiveFleet | null = data.fleet instanceof Promise ? null : data.fleet;
	let equityHistory: ForvenEquityHistory | null = null;
	let pnlRange: PnlRange = '30d';
	let walletReport: WalletPnl | null = null;
	let showCloses = false;
	let loadingScope: string | null = null;
	let walletRevision = 0;
	let schedulerJobs: SchedulerJobSummary[] = [];
	let paper: PaperSummary | null = null;
	let funnel: DashboardFunnelStage[] = [];
	let health: TaskHealth | null = null;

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
		const request = ++walletRevision;
		try {
			const report = await getWalletPnl();
			if (!disposed && request === walletRevision) walletReport = report?.account_scope === scope ? report : null;
		} catch {
			if (!disposed && request === walletRevision) walletReport = null;
		} finally {
			if (request === walletRevision) loadingScope = null;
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
		} catch (failure) {
			if (disposed) return;
			if (failure instanceof ApiError && [401, 403].includes(failure.status)) {
				if (label === 'strategies') fleet = null;
				if (label === 'schedules') schedulerJobs = [];
			}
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
		else {
			walletRevision++;
			loadingScope = null;
			walletReport = null;
		}
		completed = true;
		if (!missing.length) refreshedAt = Date.now();
	}

	$: dashboard = missing.includes('account') ? null : $forvenDashboard;
	$: risk = missing.includes('risk') ? null : $forvenRisk;
	$: currentPaper = missing.includes('paper') ? null : paper;
	$: currentHealth = missing.includes('health') ? null : health;
	$: currentFleet = missing.includes('strategies') ? null : fleet;
	$: currentSchedules = missing.includes('schedules') ? [] : schedulerJobs;
	$: wallet = walletWindow(walletReport, dashboard?.account, pnlRange, now);
	$: positionsKnown = !waiting.includes('positions') && !missing.includes('positions');
	$: liveTrades = $forvenOpenTrades.filter(isLiveTrade);
	$: prices = dashboardMarks(dashboard, $forvenLivePrices, $forvenWsConnected, now);
	$: dashboardExposure.set(waiting.length ? 'checking' : missing.some(label => primary.includes(label)) ? 'stale' : 'ready');
	$: hasLive = !$exposure.paperOnly;
	// Read-only local accounts keep their existing dashboard view and verification.
	$: sharedCapital = $pilot.mode === 'pool' && !$pilot.localNetwork;
	$: attention = buildAttentionItems({
		dashboard,
		risk,
		fleet: currentFleet,
		schedulerJobs: currentSchedules,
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
	$: views = [
		{ name: 'Positions', count: positionsKnown ? liveTrades.length : null },
		{ name: 'Strategies', count: currentFleet?.strategies.length },
		...(fleet ? [{ name: 'Fills', count: currentFleet?.recent_fills?.length }] : []),
		...(risk?.portfolio_budget_live ? [{ name: 'Wallets', count: null }] : []),
		{ name: 'Operations', count: null },
	];
	$: if (!views.some(tab => tab.name === view)) view = 'Positions';
</script>

<svelte:head>
	<title>Dashboard | Forven</title>
	<meta name="description" content="Review portfolio performance, open positions, research and system activity." />
</svelte:head>

<div class="dashboard" data-testid="dashboard">
	<CriticalAlertsBanner />
	<header>
		<div class="heading">
			<h1>Dashboard</h1>
			<span class="updated">{missing.length ? 'Partial update' : refreshedAt ? 'Updated ' + formatAge(new Date(refreshedAt).toISOString(), now) + ' ago' : 'Loading…'}</span>
		</div>
		<div class="actions">
			<button type="button" aria-label="Refresh dashboard" title="Refresh dashboard" disabled={refreshing} on:click={refresh}>
				<AgentIcon name="refresh" />
			</button>
			<a href="/risk"><AgentIcon name="tasks" />Risk</a>
			{#if !sharedCapital && hasLive && !$exposure.checking}<a class="primary" href="/live-trades">View live trades →</a>{/if}
		</div>
	</header>
	<LiveStatusBar {dashboard} {risk} fleet={currentFleet} {now} />

	{#if missing.length}
		<div class="notice" role="status">
			<span>Unavailable: {missing.join(', ')}. {refreshedAt ? 'Last full update ' + new Date(refreshedAt).toLocaleTimeString() + '. Older values may still be shown.' : 'Waiting for verified data.'}</span>
			<button type="button" disabled={refreshing} on:click={refresh}>Retry</button>
		</div>
	{/if}
	<AttentionPanel items={attention} incomplete={!!missing.length} />

	{#if $exposure.checking && !sharedCapital}
		<section role="status" class="loading">Checking account and open positions…</section>
	{:else}
		{#if sharedCapital}
			<PilotPanel view="overview" />
		{:else if hasLive}
			<AccountTiles {dashboard} {risk} fleet={currentFleet} {now} {pnlRange} wallet={showCloses ? null : wallet}>
				{#if wallet || (equityHistory && !missing.includes('equity history'))}
					<LivePnlPanel history={missing.includes('equity history') ? null : equityHistory} {wallet}
						fleet={currentFleet} bind:range={pnlRange} bind:showCloses />
				{:else}
					<p class="loading">{completed ? 'Performance history unavailable' : 'Loading performance…'}</p>
				{/if}
			</AccountTiles>
		{:else}
			<PaperOverview paper={currentPaper} {resumeManual} unavailable={missing.includes('paper')} />
		{/if}

		<WorkspaceActivity health={currentHealth} paper={currentPaper} showPaper={hasLive || sharedCapital} />

		{#if hasLive && !sharedCapital}
			{#if missing.includes('strategies') && !fleet}
				<p class="notice">Live strategy data is unavailable right now. Retrying.</p>
			{/if}
			<div role="group" aria-label="Dashboard view" class="views">
				{#each views as tab (tab.name)}
					<button type="button" aria-pressed={view === tab.name} on:click={() => view = tab.name}>
						{tab.name}
						{#if tab.count != null}<span aria-hidden="true">{tab.count}</span>{/if}
					</button>
				{/each}
			</div>
			<div hidden={view !== 'Positions'}>
				{#if positionsKnown}
					<LivePositions trades={liveTrades} {prices} budgetPositions={risk?.portfolio_budget_live?.positions ?? []} {now} />
				{:else}
					<p class="loading">Position status {completed ? 'unavailable' : 'loading…'}</p>
				{/if}
			</div>
			<div hidden={view !== 'Strategies'}>
				{#if !waiting.includes('strategies') && fleet}
					{#if !currentFleet}<p class="notice">Showing the last strategy snapshot.</p>{/if}
					<LiveStrategiesTable strategies={fleet.strategies} sizing={risk?.portfolio_budget_live?.strategy_sizing ?? []}
						liveBotsArmed={fleet.live_bots_armed ?? 0} {now} />
				{:else}
					<p class="loading">Strategy data unavailable.</p>
				{/if}
			</div>
			<div hidden={view !== 'Fills'}>
				{#if fleet}
					{#if !currentFleet}<p class="notice">Showing the last recorded fills.</p>{/if}
					<RecentFills fills={fleet.recent_fills ?? []} {now} />
				{/if}
			</div>
			<div hidden={view !== 'Wallets'}>
				{#if risk?.portfolio_budget_live}
					<WalletCapacity budget={risk.portfolio_budget_live} capacity={currentFleet?.capacity ?? null} />
				{/if}
			</div>
		{/if}

		<div hidden={view !== 'Operations' && hasLive && !sharedCapital}>
			<OpsFooter hasFunnel={hasFunnel && !missing.includes('pipeline')} paper={currentPaper} {funnel}
				health={currentHealth} healthUnreachable={missing.includes('health')} />
		</div>
		<AgentProviderBanner />
	{/if}
</div>

<style>
	.dashboard {
		container: home / inline-size; margin: 0 auto; max-width: 1440px; min-width: 0;
		display: flex; flex-direction: column; gap: 15px; padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 36px;
		font-size: 14px; font-variant-numeric: tabular-nums; color: #e9f1fe; overflow-wrap: anywhere;
	}
	header, .heading, .actions, .actions > *, .views, .views button, .notice { display: flex; align-items: center; gap: 8px; }
	header, .notice { flex-wrap: wrap; justify-content: space-between; gap: 12px; }
	h1 { margin: 0; font-size: 24px; font-weight: 600; line-height: 1.3; letter-spacing: -.65px; }
	.updated { font-size: 12px; color: #a4b5cc; }
	.actions > * { padding: 7px 11px; color: #c1d3ec; background: #111a28; font-size: 13px; font-weight: 500; border: 1px solid #2b3b52; border-radius: 8px; min-height: 35px; }
	.actions > button { padding: 8px; }
	.actions > *:hover { background: #20314a; color: white; }
	.actions .primary { color: #07182c; font-weight: 600; background: #92c5ff; border-color: #acd2ff; }
	.actions .primary:hover { background: #b4d8ff; color: #07182c; }
	button:disabled { opacity: .55; }
	.notice, .loading { padding: 12px 16px; font-size: 13px; border-radius: 10px; border: 1px solid #253146; color: #a4b5cc; background: #101824; }
	.notice { color: #f1c486; border-color: #54452e; }
	.notice button { color: #8dbfff; }
	.loading { display: grid; min-height: 125px; place-items: center; }
	.views { border-bottom: 1px solid #253146; flex-wrap: wrap; gap: 0 clamp(18px,2vw,32px); }
	.views button { color: #a4b5cc; border-bottom: 2px solid transparent; padding: 8px 0 12px; font-size: 14px; font-weight: 500; }
	.views button:hover { color: #edf4ff; }
	.views button[aria-pressed=true] { border-color: #8dbfff; color: #8dbfff; }
	.views span { padding: 1px 6px; border-radius: 5px; font-size: 11px; background: #1a2637; }
	@container home (max-width: 620px) {
		.views { justify-content: space-between; gap: 0 10px; }
		.views button { padding: 7px 0; font-size: 13px; }
		.views span { display: none; }
	}
	@container home (max-width: 465px) {
		.heading { flex-direction: column; align-items: flex-start; gap: 1px; }
		h1 { font-size: 21px; }
		.actions { gap: 5px; }
		.actions > * { padding: 6px; font-size: 12px; }
		.actions a :global(svg) { display: none; }
		.views { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 0 5px; }
		.views button { justify-content: center; }
	}
</style>
