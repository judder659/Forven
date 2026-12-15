<script lang="ts">
	import { goto } from '$app/navigation';
	import { accountPolicy, exchangeEquity, resettableHalt } from '$lib/utils/tradingDesk/gates';
	import { liveNetwork, exchangeLabel, formatUsd as formatPositionCap } from '$lib/utils/liveDashboard';
	import { onDestroy, onMount } from 'svelte';
	import {
		getForvenDashboard,
		getForvenRisk,
		type ForvenDashboardResponse,
		type ForvenRiskStatus,
	} from '$lib/api';
	import { reviewHalt, reviewReset } from '$lib/stores/operatorReview';
	import LimitReview from '$lib/components/risk/LimitReview.svelte';
	import ErrorBanner from '$lib/components/ErrorBanner.svelte';
	import LoadingState from '$lib/components/LoadingState.svelte';
	import LiveNettingPanel from '$lib/components/risk/LiveNettingPanel.svelte';
	import RegimeGatePanel from '$lib/components/risk/RegimeGatePanel.svelte';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { setPageContext } from '$lib/stores/pageContext';

	let dashboard: ForvenDashboardResponse | null = null;
	let risk: ForvenRiskStatus | null = null;
	let loading = true;
	let error = '';
	let readVersion = 0;
	let limitReview: {
		accountScope: string; network: ReturnType<typeof liveNetwork>;
		change: { kind: 'equity' } | { kind: 'cap' | 'clear'; strategy: string; current?: number; slice?: number };
	} | null = null;
	let realtime: RealtimeRefreshController | null = null;
	// FE-01/FE-03: per-source freshness. `*Stale` = that read failed on the most
	// recent poll (we may still be rendering its last-good payload);
	// `lastTelemetryAt` = the last time BOTH landed, rendered as a visible stamp so
	// a frozen page is obvious instead of looking like a calm one.
	let dashboardStale = false;
	let riskStale = false;
	let lastTelemetryAt: Date | null = null;

	$: limits = risk?.limits ?? {};
	$: portfolio = (scope === 'paper' ? risk?.portfolio_paper : risk?.portfolio) ?? {};
	$: groups = portfolio?.groups ?? {};
	$: scopedOpenPositions = scope === 'paper' ? Number(risk?.open_positions_paper ?? 0) : Number(risk?.open_positions ?? 0);
	$: accountValue = Number(dashboard?.account?.accountValue ?? dashboard?.daily_risk?.current_equity ?? 0);
	$: highWaterMark = Number(risk?.high_water_mark ?? dashboard?.risk?.high_water_mark ?? 0);
	$: dailyStartEquity = Number(risk?.daily_start_equity ?? dashboard?.daily_risk?.start_equity ?? 0);
	$: currentDrawdown = highWaterMark > 0 ? Math.max(0, (highWaterMark - accountValue) / highWaterMark) : 0;
	$: dailyLoss = dailyStartEquity > 0 ? Math.max(0, (dailyStartEquity - accountValue) / dailyStartEquity) : 0;
	// Gauges + Risk Limits bars ALWAYS grade the LIVE book against live risk
	// policy, regardless of scope — paper positions are isolated $10k sandboxes
	// with no shared budget, so grading their summed risk fractions against the
	// live 2% budget would fabricate a red alarm (88% / 2%). The paper scope's
	// exposure story lives in the Correlation Groups panel, informationally.
	$: portfolioRisk = Number(risk?.portfolio?.total_net_risk ?? 0);
	// Largest single-trade risk currently committed across open LIVE positions.
	$: perTradeRisk = Number(risk?.current_per_trade_risk ?? 0);
	// Largest paper-sandbox risk fraction, shown informationally in paper scope.
	$: paperPerTradeRisk = Number(risk?.current_per_trade_risk_paper ?? 0);
	$: paperNetRisk = Number(risk?.portfolio_paper?.total_net_risk ?? 0);
	// Paper group bars scale relative to the busiest group (no budget exists to
	// scale against); floor keeps getExposureWidth's ratio finite when empty.
	$: paperScaleBase = Math.max(
		0.0001,
		...Object.values(groups).map(
			(group) => Number(group.gross_long ?? 0) + Number(group.gross_short ?? 0)
		)
	);
	$: policy = accountPolicy(dashboard, risk);
	$: tradingAllowed = telemetryStale && policy !== false ? null : policy;
	$: canReset = !telemetryStale && resettableHalt(dashboard, risk);
	$: canAdjustLimits = !telemetryStale && !!dashboard?.account?.account_scope
		&& exchangeEquity(dashboard, Date.now()) !== null;
	$: tradingReason = dashboard?.trading_reason || (tradingAllowed === true ? 'OK' : 'Check account status');
	$: killSwitchActive = Boolean(risk?.kill_switch_active || dashboard?.risk?.kill_switch_active);
	$: dailyLossHalt = Boolean(risk?.daily_loss_halt || dashboard?.risk?.daily_loss_halt);
	$: systemPaused = Boolean(dashboard?.paused);
	$: haltBannerTitle = killSwitchActive
		? 'Kill Switch Active'
		: dailyLossHalt
			? 'Daily Loss Halt Active'
			: systemPaused
				? 'System Paused'
				: 'Trading Halted';
	$: dailyPnlUsd = dailyStartEquity > 0 ? accountValue - dailyStartEquity : 0;
	$: if (!loading) {
		setPageContext({
			summary: `Risk Command (${tradingAllowed == null ? 'Trading status unavailable' : tradingAllowed ? 'Trading OK' : haltBannerTitle}, drawdown ${(currentDrawdown * 100).toFixed(1)}%)`,
			data: {
				trading_allowed: tradingAllowed,
				kill_switch_active: killSwitchActive,
				daily_loss_halt: dailyLossHalt,
				drawdown_pct: Number((currentDrawdown * 100).toFixed(2)),
				daily_loss_pct: Number((dailyLoss * 100).toFixed(2)),
				open_positions: scopedOpenPositions,
			},
		});
	}

	$: recovery = dashboard?.recovery ?? null;
	$: recoveryActive = Boolean(recovery?.active || risk?.recovery_active);
	$: recoverySummary = recovery?.summary || risk?.recovery_summary || '';
	$: recoveryRequiresOperator = Boolean(recovery?.requires_operator || risk?.recovery_requires_operator);

	// PORT-1: the LIVE account-level portfolio budget (dollar risk-to-stop and net
	// exposure vs real equity) — the admission gate every new live position passes.
	$: liveBudget = dashboard?.account?.degraded ? null : risk?.portfolio_budget_live ?? null;
	$: liveBudgetRiskUsed = Number(liveBudget?.total_open_risk_usd ?? 0);
	$: liveBudgetRiskLimit = Number(liveBudget?.total_open_risk_limit_usd ?? 0);
	$: liveBudgetAssets = Object.entries(liveBudget?.per_asset ?? {});
	$: liveBudgetGroups = Object.entries(liveBudget?.per_group ?? {});
	// BOOK-BUDGET-1: per-wallet (direction book) capacity vs usage.
	$: liveBudgetBooks = Object.entries(liveBudget?.per_book ?? {});
	// SLICE-1: "no ceiling" is no longer a gap to warn about — it is the DEFAULT
	// (the account is split equally across the live cohort). Only warn when the
	// slice itself cannot be resolved, which is the case that genuinely leaves a
	// strategy bounded by nothing but the account-wide caps.
	$: capitalSlice = liveBudget?.capital_slice ?? null;
	$: sliceUnavailable = Boolean(capitalSlice && !capitalSlice.slice_usd);
	$: ceilingsMissing = sliceUnavailable ? (liveBudget?.ceilings_missing ?? []) : [];
	$: strategySizing = liveBudget?.strategy_sizing ?? [];
	// LIQ-1: order-time liquidity guard state + recent admit/block decisions.
	$: liquidityGuard = risk?.liquidity_guard_live ?? null;
	$: liquidityDecisions = liquidityGuard?.recent_decisions ?? [];

	function formatBudgetUsd(value: number): string {
		return `$${Math.abs(value).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
	}

	$: circuitBreakers = dashboard?.circuit_breakers
		? [
				{ label: 'Price Feed', state: dashboard.circuit_breakers.hl_price },
				{ label: 'Trade', state: dashboard.circuit_breakers.hl_trade },
				{ label: 'Account', state: dashboard.circuit_breakers.hl_account },
			].filter((cb) => cb.state)
		: [];

	// FE-01: the gauges need BOTH sources. Drawdown/daily-loss come from
	// /api/dashboard, but every LIMIT they are graded against (`risk.limits`) and
	// the portfolio risk figure come from /api/risk. With `||` here, a failed
	// /api/risk while /api/dashboard succeeded rendered three confident 0.00%
	// gauges against fabricated default limits and NO error banner — the page
	// claimed "no drawdown, no risk" precisely when it had stopped knowing.
	$: hasRiskData = dashboard !== null && !dashboard.account?.degraded && risk !== null && [
		dashboard.account?.accountValue ?? dashboard.daily_risk?.current_equity,
		risk.high_water_mark ?? dashboard.risk?.high_water_mark,
		risk.daily_start_equity ?? dashboard.daily_risk?.start_equity,
		risk.portfolio?.total_net_risk, risk.current_per_trade_risk,
		limits.max_drawdown, limits.daily_loss_limit, limits.portfolio_budget, limits.max_risk_per_trade,
	].every(value => typeof value === 'number' && Number.isFinite(value));
	// A source that failed on the LAST poll while we still hold its previous
	// payload: the numbers on screen are real but no longer current. Never
	// substitute zeros for this — say so instead.
	$: telemetryStale = dashboardStale || riskStale;
	$: staleSources = [dashboardStale ? 'dashboard' : '', riskStale ? 'risk' : '']
		.filter(Boolean)
		.join(' + ');

	$: gauges = [
		{ label: 'Drawdown', value: currentDrawdown, max: Number(limits.max_drawdown) },
		{ label: 'Daily Loss', value: dailyLoss, max: Number(limits.daily_loss_limit) },
		{ label: 'Portfolio Risk', value: portfolioRisk, max: Number(limits.portfolio_budget) },
	];

	$: limitBars = [
		{ label: 'Max Drawdown', current: currentDrawdown, max: Number(limits.max_drawdown) },
		{ label: 'Daily Loss Limit', current: dailyLoss, max: Number(limits.daily_loss_limit) },
		{ label: 'Portfolio Budget', current: portfolioRisk, max: Number(limits.portfolio_budget) },
		{ label: 'Per-Trade Max', current: perTradeRisk, max: Number(limits.max_risk_per_trade) },
	];

	function breakerColor(state?: string): string {
		const s = (state ?? '').toLowerCase();
		if (s === 'open' || s === 'tripped' || s === 'error') return 'text-red-400 border-red-800';
		if (s === 'half_open' || s === 'half-open' || s === 'degraded' || s === 'warning')
			return 'text-yellow-400 border-yellow-800';
		return 'text-emerald-400 border-emerald-800';
	}

	function clampPercent(value: number): number {
		return Math.max(0, Math.min(100, value));
	}

	function gaugeRatio(value: number, max: number): number {
		if (!max || max <= 0) return 0;
		return clampPercent((value / max) * 100);
	}

	function gaugeColor(value: number, max: number): string {
		if (!max || max <= 0) return '#666';
		const ratio = value / max;
		if (ratio >= 1) return '#ef4444';
		if (ratio >= 0.75) return '#eab308';
		return '#10b981';
	}

	function formatPct(value: number): string {
		return `${(value * 100).toFixed(2)}%`;
	}

	function formatUsd(value: number): string {
		return `${value >= 0 ? '+' : '-'}$${Math.abs(value).toFixed(2)}`;
	}

	function getExposureWidth(value: number, budget: number): number {
		if (!(budget > 0)) return 0;
		const base = budget;
		const ratio = Math.abs(value) / base;
		return Math.max(2, Math.min(50, ratio * 50));
	}

	async function loadRiskData() {
		const read = ++readVersion;
		const [dashboardResult, riskResult] = await Promise.allSettled([
			getForvenDashboard(),
			getForvenRisk(),
		]);

		if (read !== readVersion) return;
		error = '';
		if (dashboardResult.status === 'fulfilled' && dashboardResult.value) {
			dashboard = dashboardResult.value;
			dashboardStale = false;
		} else {
			dashboardStale = true;
		}

		if (riskResult.status === 'fulfilled' && riskResult.value) {
			risk = riskResult.value;
			riskStale = false;
		} else {
			riskStale = true;
		}

		if (dashboardStale && riskStale) {
			error = 'Risk telemetry unavailable.';
		}

		// FE-03: only stamp when BOTH reads landed — the gauges are a joint
		// product, so a half-fresh page is a stale page.
		if (!dashboardStale && !riskStale) lastTelemetryAt = new Date();

		loading = false;
	}

	function requestLimit(kind: 'equity' | 'cap' | 'clear', strategy = '', current?: number): void {
		const accountScope = dashboard?.account?.account_scope;
		if (limitReview || !canAdjustLimits || !accountScope || exchangeEquity(dashboard, Date.now()) === null) {
			error = 'Refresh Risk and check the live wallet before changing these limits.';
			return;
		}
		limitReview = {
			accountScope, network: liveNetwork(dashboard),
			change: kind === 'equity' ? { kind } : { kind, strategy, current, slice: capitalSlice?.slice_usd ?? undefined },
		};
	}

	// Live/Paper scope for the position-derived panels. Live-only guard panels
	// (portfolio budget, liquidity) hide under PAPER; global halts stay visible
	// in both scopes (the kill switch halts paper too).
	type RiskScope = 'live' | 'paper';
	const RISK_SCOPE_KEY = 'forven:risk:scope';
	let scope: RiskScope = 'live';

	function setScope(next: RiskScope) {
		scope = next;
		const url = new URL(window.location.href);
		if (url.searchParams.has('scope')) {
			url.searchParams.set('scope', next);
			void goto(url, { replaceState: true, keepFocus: true, noScroll: true });
		}
		try {
			localStorage.setItem(RISK_SCOPE_KEY, next);
		} catch {
			/* storage unavailable — scope just won't persist */
		}
	}

	onMount(() => {
		const requested = new URLSearchParams(window.location.search).get('scope');
		if (requested === 'paper' || requested === 'live') {
			scope = requested;
		} else {
			try {
				const stored = localStorage.getItem(RISK_SCOPE_KEY);
				if (stored === 'paper' || stored === 'live') scope = stored;
			} catch { /* optional */ }
		}
		void loadRiskData();
		window.addEventListener('forven:risk-action', loadRiskData);
		// FE-03: keep the interval poller running EVEN while the websocket is
		// connected. Drawdown, equity and daily PnL move with the mark, and mark
		// movement emits none of the whitelisted WS events — with the default
		// (poll only while WS is offline) these gauges froze for hours on a
		// healthy socket, which is exactly when an operator trusts them most.
		realtime = createRealtimeRefresh(loadRiskData, {
			seeded: true, fallbackMs: 20_000,
			wsDebounceMs: 1200,
			pollWhenWsOfflineOnly: false,
		});
		realtime.start();
		return () => window.removeEventListener('forven:risk-action', loadRiskData);
	});

	onDestroy(() => {
		readVersion++;
		realtime?.stop();
		realtime = null;
	});
</script>

<svelte:head>
	<title>Risk | Forven</title>
	<meta name="description" content="Monitor drawdown, kill-switch state, and live portfolio risk guardrails." />
</svelte:head>

{#if limitReview}
	<LimitReview {...limitReview} dismiss={() => limitReview = null} refresh={() => void loadRiskData()} />
{/if}

<div class="h-full overflow-y-auto p-4 space-y-4">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div class="flex flex-wrap items-center gap-3">
			<svg class="w-6 h-6 text-red-400" viewBox="0 0 24 24" fill="currentColor">
				<path d="M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm0 11H5V6.3l7-3.11v8.8h7c-.53 4.12-3.28 7.79-7 8.94V12z" />
			</svg>
			<h1 class="text-[22px] font-semibold tracking-[-0.01em] text-sc-ink">Risk</h1>
			<div class="inline-flex border border-sc-line2" role="group" aria-label="risk scope">
				<button
					class="border-r border-sc-line2 px-3 py-1 text-[12px] {scope === 'live'
						? 'bg-red-950/60 font-medium text-red-300'
						: 'text-sc-ink2 hover:text-sc-ink'}"
					aria-pressed={scope === 'live'} on:click={() => setScope('live')}
				>
					Live
				</button>
				<button
					class="px-3 py-1 text-[12px] {scope === 'paper'
						? 'bg-sc-ink font-medium text-black'
						: 'text-sc-ink2 hover:text-sc-ink'}"
					aria-pressed={scope === 'paper'} on:click={() => setScope('paper')}
				>
					Paper
				</button>
			</div>
			<span class="text-[10px] text-sc-ink3">
				{scope === 'live' ? exchangeLabel(liveNetwork(dashboard)) : 'paper sandboxes · $10k each, no shared budget'}
			</span>
		</div>
		<div class="flex items-center gap-2">
			<button
				type="button"
				class="rounded-md text-[12px] border border-red-800 bg-red-950/30 px-3 py-1.5 font-medium text-red-300 hover:bg-red-900/50 hover:text-red-100 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
				on:click={() => reviewHalt(dashboard)}
				title="Pause new entries and request exits for live positions in all wallets"
			>
				Emergency Halt
			</button>
			<a href="/settings#trading" class="text-xs border border-sc-line2 px-3 py-1.5 text-sc-ink2 hover:text-sc-ink hover:border-sc-line2 transition-colors">
				Trading settings
			</a>
		</div>
	</div>

	{#if error}<ErrorBanner message={error} tone="error" />{/if}
	{#if loading}<LoadingState message="Loading risk readings…" />{/if}
	{#if tradingAllowed === false}
		<div class="border p-4 flex flex-wrap items-start justify-between gap-4 {killSwitchActive ? 'border-red-800 bg-red-950/20' : dailyLossHalt ? 'border-yellow-800 bg-yellow-950/20' : 'border-yellow-700/60 bg-yellow-950/10'}">
			<div>
				<div class="text-sm font-bold tracking-wider uppercase {killSwitchActive ? 'text-red-300' : 'text-yellow-300'}">
					{haltBannerTitle}
				</div>
				<div class="text-xs mt-1 {killSwitchActive ? 'text-red-200/90' : 'text-yellow-100/90'}">
					{tradingReason}
					{#if killSwitchActive && risk?.kill_switch_triggered_at}
						Triggered at {new Date(risk.kill_switch_triggered_at).toLocaleString()}.
					{/if}
				</div>
			</div>
			{#if canReset}
				<button class="terminal-button" on:click={() => reviewReset(dashboard, risk)}>Reset Trading Halt</button>
			{:else}
				<a href="/diagnostics" class="text-sm underline">Review diagnostics</a>
			{/if}
		</div>
	{/if}

	{#if recoveryActive}
		<div class="border p-4 {recoveryRequiresOperator ? 'border-red-800 bg-red-950/20' : 'border-yellow-700/60 bg-yellow-950/10'}">
			<div class="flex items-center gap-2">
				<span class="text-sm font-bold tracking-wider uppercase {recoveryRequiresOperator ? 'text-red-300' : 'text-yellow-300'}">
					Position Recovery {recoveryRequiresOperator ? '— Operator Intervention Required' : 'In Progress'}
				</span>
				{#if recovery?.status}
					<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] border px-2 py-0.5 {recoveryRequiresOperator ? 'text-red-200 border-red-800' : 'text-yellow-200 border-yellow-800'}">
						{recovery.status}
					</span>
				{/if}
			</div>
			{#if recoverySummary}
				<div class="text-xs mt-1 {recoveryRequiresOperator ? 'text-red-200/90' : 'text-yellow-100/90'}">
					{recoverySummary}
				</div>
			{/if}
			<div class="mt-2 flex flex-wrap gap-4 text-[11px] text-sc-ink2">
				<span>Positions: <span class="text-sc-ink">{recovery?.position_count ?? 0}</span></span>
				<span>Discrepancies: <span class="text-sc-ink">{recovery?.discrepancy_count ?? 0}</span></span>
				<span>Open orders: <span class="text-sc-ink">{recovery?.open_order_count ?? 0}</span></span>
				{#if recovery?.last_checked_at}
					<span>Checked: <span class="text-sc-ink">{new Date(recovery.last_checked_at).toLocaleString()}</span></span>
				{/if}
			</div>
		</div>
	{/if}

	<!-- FE-01/FE-03: staleness strip + explicit "as of" stamp. A risk page that
	     silently stops updating is worse than one that admits it. -->
	<div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
		<span class="text-sc-ink3">
			Telemetry as of
			<span class="text-sc-ink2">{lastTelemetryAt ? lastTelemetryAt.toLocaleTimeString() : '—'}</span>
		</span>
		{#if telemetryStale}
			<span role="status" class="border border-amber-800 bg-amber-500/10 px-2 py-1 text-amber-300">
				{staleSources} unavailable. Readings may be out of date.
				<button class="ml-1 underline" on:click={loadRiskData}>Retry</button>
			</span>
		{:else if !loading && !canAdjustLimits}
			<a href="/settings#trading" class="text-sc-accent underline">Verify a live wallet to adjust caps and equity baselines</a>
		{/if}
	</div>

	<nav aria-label="Risk sections" class="flex flex-wrap gap-x-5 gap-y-2 border-b border-sc-line pb-3 text-sc-accent">
		{#if hasRiskData}<a href="#limits" class="hover:underline">Trading status and limits</a>{/if}
		{#if scope === 'live' && liveBudget}<a href="#budget" class="hover:underline">Portfolio budget</a>{/if}
		{#if scope === 'live' && liquidityGuard}<a href="#liquidity" class="hover:underline">Liquidity</a>{/if}
		<a href="#correlations" class="hover:underline">Correlation groups</a>
	</nav>

	{#if circuitBreakers.length > 0}
		<div class="flex flex-wrap items-center gap-2">
			<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Circuit Breakers</span>
			{#each circuitBreakers as cb}
				<span class={`text-[11px] px-2 py-1 border ${breakerColor(cb.state)}`}>
					{cb.label}: {cb.state}
				</span>
			{/each}
		</div>
	{/if}

	{#if hasRiskData}
	<div class="grid grid-cols-1 md:grid-cols-3 gap-4">
		{#each gauges as gauge}
			{@const ratio = gaugeRatio(gauge.value, gauge.max)}
			{@const color = gaugeColor(gauge.value, gauge.max)}
			<div class="rounded-md border border-sc-line bg-sc-panel p-4">
				<div class="flex items-center gap-4">
					<div class="relative w-20 h-20 rounded-full" style={`background: conic-gradient(${color} ${ratio * 3.6}deg, #222 0deg);`}>
						<div class="absolute inset-2 rounded-full bg-sc-panel flex items-center justify-center text-[11px] font-bold text-sc-ink2">
							{formatPct(gauge.value)}
						</div>
					</div>
					<div class="min-w-0">
						<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">{gauge.label}</div>
						<div class={`text-lg font-bold ${ratio >= 100 ? 'text-red-400' : ratio >= 75 ? 'text-yellow-400' : 'text-emerald-400'}`}>
							{formatPct(gauge.value)}
						</div>
						<div class="text-[10px] text-sc-ink3">Limit: {formatPct(gauge.max)}</div>
					</div>
				</div>
			</div>
		{/each}
	</div>

	<div id="limits" class="grid scroll-mt-4 grid-cols-1 lg:grid-cols-2 gap-4">
		<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3">
			<div class="flex items-center justify-between">
				<h2 class="text-[14px] font-semibold text-sc-ink">
					Trading Status
					<span class="ml-2 border border-sc-line2 px-1.5 py-0.5 text-[9px] font-normal tracking-wider text-sc-ink3" title="Kill switch, daily-loss halt, and equity anchors are driven by live account equity but halt PAPER trading too">GLOBAL</span>
				</h2>
				<span class={`text-xs px-2 py-1 border ${tradingAllowed == null ? 'text-sc-ink3' : tradingAllowed ? 'text-emerald-400 border-emerald-800' : 'text-red-400 border-red-800'}`}>
					{tradingAllowed == null ? 'Unknown' : tradingAllowed ? (dashboard?.account?.source === 'paper' ? 'Simulated account' : 'Allowed by policy') : 'Halted'}
				</span>
			</div>
			<div class="text-xs text-sc-ink2">{tradingReason}</div>
			<div class="grid grid-cols-1 md:grid-cols-2 gap-3 pt-2">
				<div class="rounded-md border border-sc-line bg-sc-panel p-3">
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 mb-1">Daily PnL</div>
					<div class={`text-base font-bold ${dailyPnlUsd >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>{formatUsd(dailyPnlUsd)}</div>
				</div>
				<div class="rounded-md border border-sc-line bg-sc-panel p-3">
					<div class="flex items-center justify-between mb-1">
						<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Equity Anchors</div>
						<button
							type="button"
							disabled={!canAdjustLimits}
							class="rounded-md border border-sc-line2 px-1.5 py-0.5 text-[12px] text-sc-ink3 transition hover:text-sc-ink disabled:opacity-50"
							title="Reset the high-water mark and daily starting equity from a fresh wallet balance"
							on:click={() => requestLimit('equity')}
						>Reset baselines</button>
					</div>
					<div class="text-xs text-sc-ink2">High-water mark ${highWaterMark.toFixed(2)}</div>
					<div class="text-xs text-sc-ink2">Daily Start: ${dailyStartEquity.toFixed(2)}</div>
				</div>
			</div>
		</div>

		<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3">
			<h2 class="text-[14px] font-semibold text-sc-ink">
				Risk Limits
				<span class="ml-2 border border-sc-line2 px-1.5 py-0.5 text-[9px] font-normal tracking-wider text-sc-ink3" title="These bars always grade the LIVE book against live risk policy — paper sandboxes have no shared budget to grade">LIVE POLICY</span>
			</h2>
			{#each limitBars as bar}
				<div class="space-y-1">
					<div class="flex items-center justify-between text-[11px]">
						<span class="text-sc-ink2">{bar.label}</span>
						<span class={bar.current > bar.max ? 'text-red-400' : 'text-sc-ink2'}>
							{formatPct(bar.current)} / {formatPct(bar.max)}
						</span>
					</div>
					<div class="h-2 bg-sc-raise overflow-hidden">
						<div
							class={`h-full ${bar.current > bar.max ? 'bg-red-500' : 'bg-emerald-500'}`}
							style={`width: ${clampPercent(bar.max > 0 ? (bar.current / bar.max) * 100 : 0)}%;`}
						></div>
					</div>
				</div>
			{/each}
		</div>
	</div>
	{:else if !loading}
		<div class="border border-[#3a2f1a] bg-[#161208] p-4 text-sm text-yellow-200">
			{#if dashboard?.account?.degraded}
				Wallet data is incomplete. Waiting for current balances before showing risk gauges and available capital.
			{:else}
				Risk telemetry is incomplete{staleSources ? ` (${staleSources} unavailable)` : ''}. Gauges and
				limits are hidden on purpose — rendering them from a partial read would show 0.00% where the
				true value is simply unknown.
			{/if}
		</div>
	{/if}

	{#if scope === 'live' && liveBudget}
	<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3">
		<div class="flex items-center justify-between">
			<h2 id="budget" class="scroll-mt-8 text-[14px] font-semibold text-sc-ink">Live Portfolio Budget</h2>
			<div class="flex items-center gap-2">
				<span class={`text-xs px-2 py-1 border ${liveBudget.enabled ? 'text-emerald-400 border-emerald-800' : 'text-yellow-400 border-yellow-800'}`}>
					{liveBudget.enabled ? 'Enforcing' : 'Disabled'}
				</span>
				<a href="/settings#trading/risk.live_max_total_open_risk_pct" class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 hover:text-sc-ink2 transition-colors">Edit caps</a>
			</div>
		</div>
		<p class="text-[11px] text-sc-ink3">
			Account-level admission gate for new LIVE positions — total dollars at risk to stops, plus net
			exposure per asset and per correlated group, all against account equity. Paper strategies
			keep their own isolated $10k sandboxes and are not counted here.
		</p>

		{#if liveBudget.ceiling_error}
			<div role="alert" class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-red-800 bg-red-950/20 p-3 text-red-300">
				<span>{liveBudget.ceiling_error}</span>
				<button type="button" class="terminal-button" on:click={loadRiskData}>Retry</button>
			</div>
		{/if}
		{#if !liveBudget.equity_available}
			<div class="border border-red-800 bg-red-950/20 px-3 py-2 text-xs text-red-200">
				Account equity snapshot unavailable — the budget gate is FAILING CLOSED (new live opens are blocked)
				until the daemon equity feed recovers.
			</div>
		{/if}
		{#if (liveBudget.stops_missing ?? 0) > 0}
			<div class="border border-yellow-800 bg-yellow-950/20 px-3 py-2 text-xs text-yellow-200">
				{liveBudget.stops_missing} open live position(s) carry no recorded stop — their risk is counted at a
				conservative 3% of notional.
			</div>
		{/if}
		{#if ceilingsMissing.length > 0}
			<div class="border border-yellow-800 bg-yellow-950/20 px-3 py-2 text-xs text-yellow-200">
				<div>
					{ceilingsMissing.length} live strategy(ies) have no go-live notional ceiling recorded — only the
					account-wide caps bound them.
				</div>
				<div class="mt-1.5 flex flex-wrap gap-1.5">
					{#each ceilingsMissing as sid}
						<button
							type="button"
							class="rounded-md border border-yellow-700 bg-yellow-950/40 px-2 py-0.5 text-[11px] text-yellow-100 transition hover:bg-yellow-900/40"
							disabled={!canAdjustLimits} on:click={() => requestLimit('cap', sid)}
						>Set ceiling for {sid}</button>
					{/each}
				</div>
			</div>
		{/if}
		{#if strategySizing.length > 0}
			<div class="pt-1">
				<div class="flex items-baseline justify-between mb-1">
					<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Position sizing</div>
					{#if capitalSlice?.slice_usd}
						<div class="text-[10px] text-sc-ink3">
							account split {capitalSlice.cohort_size} ways &middot;
							<span class="text-sc-ink2">{formatBudgetUsd(Number(capitalSlice.slice_usd))}</span> each
						</div>
					{/if}
				</div>
				<div class="grid grid-cols-1 md:grid-cols-2 gap-2">
					{#each strategySizing as row}
						{@const stage = String(row.stage ?? '')}
						{@const isManual = row.mode === 'manual'}
						<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2 text-[11px]">
							<div class="flex items-center justify-between gap-2">
								<span class="flex items-center gap-2 min-w-0">
									<a
										href={`/lab/strategy/${row.strategy_id}`}
										class="font-mono text-sc-ink hover:text-sc-ink2">{row.strategy_id}</a
									>
									{#if stage}
										<span
											class="border px-1 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {stage ===
											'live_graduated'
												? 'border-red-900 text-red-400'
												: 'border-sc-line2 text-sc-ink3'}"
											title={stage === 'live_graduated'
												? 'Live strategy'
												: `Armed for live while at ${stage} stage`}
										>
											{stage === 'live_graduated' ? 'LIVE' : stage}
										</span>
									{/if}
								</span>
								<span
									class="border px-1 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {isManual
										? 'border-[#3a3a1a] text-yellow-500'
										: 'border-[#1a3a2a] text-emerald-500'}"
									title={isManual
										? 'You set a fixed cap for this strategy'
										: 'The system divides the account equally and re-divides it automatically'}
								>
									{isManual ? 'Manual' : 'System'}
								</span>
							</div>
							<div class="mt-1.5 flex items-center justify-between gap-2">
								<span class="text-sc-ink2">
									{#if row.effective_usd}
										<span class="text-sc-ink">{formatPositionCap(Number(row.effective_usd))}</span>
										max position
										{#if isManual && row.slice_usd}
											<span class="text-sc-ink3">
												&middot; system would give {formatPositionCap(Number(row.slice_usd))}
											</span>
										{/if}
									{:else}
										<span class="text-yellow-500">size unavailable</span>
									{/if}
								</span>
								<span class="flex items-center gap-1.5">
									{#if isManual}
										<button
											type="button"
											class="rounded-md border border-sc-line2 px-1.5 py-0.5 text-[12px] text-sc-ink3 transition hover:text-sc-ink"
											disabled={!canAdjustLimits} on:click={() => requestLimit('clear', row.strategy_id, row.manual_usd ?? undefined)}
											title="Remove the manual cap and use this strategy's equal share of the account"
										>Use system</button>
									{/if}
									<button
										type="button"
										class="rounded-md border border-sc-line2 px-1.5 py-0.5 text-[12px] text-sc-ink3 transition hover:text-sc-ink"
										disabled={!canAdjustLimits}
										on:click={() => requestLimit('cap', row.strategy_id, row.manual_usd ?? undefined)}
									>{isManual ? 'Edit' : 'Set my own'}</button>
								</span>
							</div>
						</div>
					{/each}
				</div>
				<div class="mt-1.5 text-[10px] text-sc-ink3">
					System sizing gives each live strategy an equal share of the account, re-divided as the
					balance moves or strategies are added. A manual cap only ever makes a position smaller —
					the lower of the two wins. Either way the figure is POSITION SIZE, not the amount at risk:
					the stop bounds the loss and sits much closer.
				</div>
			</div>
		{/if}

		<div class="space-y-1">
			<div class="flex items-center justify-between text-[11px]">
				<span class="text-sc-ink2">Total open risk (to stops)</span>
				<span class={liveBudgetRiskLimit > 0 && liveBudgetRiskUsed > liveBudgetRiskLimit ? 'text-red-400' : 'text-sc-ink2'}>
					{formatBudgetUsd(liveBudgetRiskUsed)} / {liveBudgetRiskLimit > 0 ? formatBudgetUsd(liveBudgetRiskLimit) : '—'}
					{#if liveBudget.limits_pct?.live_max_total_open_risk_pct}
						<span class="text-sc-ink3">({liveBudget.limits_pct.live_max_total_open_risk_pct}% of equity)</span>
					{/if}
				</span>
			</div>
			<div class="h-2 bg-sc-raise overflow-hidden">
				<div
					class={`h-full ${liveBudgetRiskLimit > 0 && liveBudgetRiskUsed / liveBudgetRiskLimit >= 1 ? 'bg-red-500' : liveBudgetRiskLimit > 0 && liveBudgetRiskUsed / liveBudgetRiskLimit >= 0.75 ? 'bg-yellow-500' : 'bg-emerald-500'}`}
					style={`width: ${clampPercent(liveBudgetRiskLimit > 0 ? (liveBudgetRiskUsed / liveBudgetRiskLimit) * 100 : 0)}%;`}
				></div>
			</div>
		</div>

		{#if liveBudgetBooks.length > 0}
			<div class="space-y-2 pt-1">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Per-wallet capacity (direction books)</div>
				{#each liveBudgetBooks as [bookName, b]}
					{@const used = Number(b.margin_usd ?? 0)}
					{@const bookCap = Number(b.limit_usd ?? 0)}
					{@const bookEq = Number(b.equity_usd ?? 0)}
					<div class="space-y-1">
						<div class="flex items-center justify-between text-[11px]">
							<span class="text-sc-ink2 capitalize">{bookName} wallet
								{#if bookEq > 0}<span class="text-sc-ink3">(${bookEq.toLocaleString(undefined, { maximumFractionDigits: 0 })} equity, {b.positions ?? 0} pos)</span>{/if}
							</span>
							<span class={bookCap > 0 && used > bookCap ? 'text-red-400' : 'text-sc-ink2'}>
								{formatBudgetUsd(used)} / {bookCap > 0 ? formatBudgetUsd(bookCap) : '—'} margin
							</span>
						</div>
						<div class="h-1.5 bg-sc-raise overflow-hidden">
							<div
								class={`h-full ${bookCap > 0 && used / bookCap >= 1 ? 'bg-red-500' : bookCap > 0 && used / bookCap >= 0.75 ? 'bg-yellow-500' : 'bg-emerald-600'}`}
								style={`width: ${clampPercent(bookCap > 0 ? (used / bookCap) * 100 : 0)}%;`}
							></div>
						</div>
					</div>
				{/each}
			</div>
		{/if}

		{#if liveBudgetGroups.length > 0}
			<div class="space-y-2 pt-1">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Correlated-group net exposure</div>
				{#each liveBudgetGroups as [name, g]}
					{@const net = Number(g.net_notional_usd ?? 0)}
					{@const cap = Number(g.limit_usd ?? 0)}
					<div class="space-y-1">
						<div class="flex items-center justify-between text-[11px]">
							<span class="text-sc-ink2">{name} <span class="text-sc-ink3">({g.positions} pos)</span></span>
							<span class={cap > 0 && Math.abs(net) > cap ? 'text-red-400' : net >= 0 ? 'text-emerald-400' : 'text-red-300'}>
								{net >= 0 ? 'net long' : 'net short'} {formatBudgetUsd(net)} / {cap > 0 ? formatBudgetUsd(cap) : '—'}
							</span>
						</div>
						<div class="h-1.5 bg-sc-raise overflow-hidden">
							<div
								class={`h-full ${cap > 0 && Math.abs(net) / cap >= 1 ? 'bg-red-500' : net >= 0 ? 'bg-emerald-600' : 'bg-red-600'}`}
								style={`width: ${clampPercent(cap > 0 ? (Math.abs(net) / cap) * 100 : 0)}%;`}
							></div>
						</div>
					</div>
				{/each}
			</div>
		{/if}

		{#if liveBudgetAssets.length > 0}
			<div class="pt-1">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 mb-1">Per-asset</div>
				<div class="grid grid-cols-1 md:grid-cols-2 gap-2">
					{#each liveBudgetAssets as [assetName, a]}
						{@const anet = Number(a.net_notional_usd ?? 0)}
						<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2 flex items-center justify-between text-[11px]">
							<span class="font-bold text-sc-ink2">{assetName} <span class="font-normal text-sc-ink3">({a.positions})</span></span>
							<span class="text-sc-ink2">
								<span class={anet >= 0 ? 'text-emerald-400' : 'text-red-300'}>{anet >= 0 ? '+' : '−'}{formatBudgetUsd(anet)}</span>
								<span class="text-sc-ink3"> · risk {formatBudgetUsd(Number(a.risk_usd ?? 0))}</span>
							</span>
						</div>
					{/each}
				</div>
			</div>
		{:else}
			<div class="text-xs text-sc-ink3">No open live positions — full budget available.</div>
		{/if}
	</div>
	{/if}

	{#if scope === 'live' && liquidityGuard}
	<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3">
		<div class="flex items-center justify-between">
			<h2 id="liquidity" class="scroll-mt-8 text-[14px] font-semibold text-sc-ink">Liquidity Guard</h2>
			<div class="flex items-center gap-2">
				<span class={`text-xs px-2 py-1 border ${liquidityGuard.enabled ? 'text-emerald-400 border-emerald-800' : 'text-yellow-400 border-yellow-800'}`}>
					{liquidityGuard.enabled ? 'Enforcing' : liquidityGuard.enabled === false ? 'Disabled' : 'Unavailable'}
				</span>
				<a href="/settings#trading/risk.live_liquidity_guard_enabled" class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 hover:text-sc-ink2 transition-colors">Edit limits</a>
			</div>
		</div>
		<p class="text-[11px] text-sc-ink3">
			Pre-trade microstructure checks on every live OPEN order — 24h volume floor, max spread, max share
			of near-mid book depth, and max estimated price impact, measured against the mainnet book. Fails
			closed when market data is unavailable; closes are never blocked.
		</p>
		{#if liquidityGuard.limits}
			<div class="grid grid-cols-2 md:grid-cols-5 gap-2 text-[11px]">
				<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
					<div class="text-sc-ink3">Min 24h volume</div>
					<div class="text-sc-ink2">{formatBudgetUsd(Number(liquidityGuard.limits.live_min_daily_volume_usd ?? 0))}</div>
				</div>
				<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
					<div class="text-sc-ink3">Max spread</div>
					<div class="text-sc-ink2">{Number(liquidityGuard.limits.live_max_spread_bps ?? 0)} bps</div>
				</div>
				<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
					<div class="text-sc-ink3">Depth window</div>
					<div class="text-sc-ink2">{Number(liquidityGuard.limits.live_book_depth_window_bps ?? 0)} bps</div>
				</div>
				<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
					<div class="text-sc-ink3">Max depth share</div>
					<div class="text-sc-ink2">{Number(liquidityGuard.limits.live_max_book_participation_pct ?? 0)}%</div>
				</div>
				<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2">
					<div class="text-sc-ink3">Max price impact</div>
					<div class="text-sc-ink2">{Number(liquidityGuard.limits.live_max_price_impact_bps ?? 0)} bps</div>
				</div>
			</div>
		{/if}
		{#if liquidityDecisions.length > 0}
			<div class="pt-1">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 mb-1">Recent order checks</div>
				<div class="space-y-1">
					{#each liquidityDecisions.slice(0, 8) as decision}
						<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-1.5 flex items-center gap-2 text-[11px]">
							<span class={`px-1.5 py-0.5 border text-[10px] uppercase ${decision.allowed ? 'text-emerald-400 border-emerald-800' : 'text-red-400 border-red-800'}`}>
								{decision.allowed ? 'Pass' : 'Block'}
							</span>
							<span class="font-bold text-sc-ink2">{decision.asset}</span>
							<span class="text-sc-ink3 uppercase text-[10px]">{decision.side}</span>
							<span class="text-sc-ink3 truncate" title={decision.reason}>{decision.reason}</span>
						</div>
					{/each}
				</div>
			</div>
		{:else}
			<div class="text-xs text-sc-ink3">No live orders checked since the backend started.</div>
		{/if}
	</div>
	{/if}

	{#if scope === 'paper'}
		<div class="rounded-md border border-sc-line bg-sc-panel px-4 py-2 text-[11px] text-sc-ink3">
			Live-only guards (Portfolio Budget, Liquidity Guard) are hidden in PAPER scope —
			paper sessions are isolated $10k sandboxes and never share a budget.
		</div>
	{/if}

	{#if scope === 'live'}
		<LiveNettingPanel />
	{/if}

	<RegimeGatePanel gate={risk?.regime_gate} {scope} on:changed={() => loadRiskData()} />

	<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3">
		<div class="flex items-center justify-between">
			<h2 id="correlations" class="scroll-mt-8 text-[14px] font-semibold text-sc-ink">
				Correlation Groups
				<span class="ml-2 border px-1.5 py-0.5 text-[9px] font-normal tracking-wider {scope === 'live' ? 'border-red-900 text-red-400' : 'border-sc-line2 text-sc-ink2'}">{scope.toUpperCase()}</span>
			</h2>
			<span class="text-[11px] text-sc-ink3">{scopedOpenPositions} open position{scopedOpenPositions === 1 ? '' : 's'}</span>
		</div>
		{#if scope === 'paper'}
			<p class="text-[10px] text-sc-ink3">
				Informational — values are risk fractions of each strategy's own $10k sandbox and are
				never graded against the live budget. Paper net {formatPct(paperNetRisk)} · largest
				single paper position {formatPct(paperPerTradeRisk)}.
			</p>
		{/if}
		{#if Object.entries(groups).length === 0}
			<div class="text-xs text-sc-ink3">No active position groups.</div>
		{:else}
			<div class="space-y-3">
				{#each Object.entries(groups) as [name, group]}
					{@const budget = scope === 'paper' ? paperScaleBase : Number(limits.portfolio_budget)}
					{@const longValue = Number(group.gross_long ?? 0)}
					{@const shortValue = Number(group.gross_short ?? 0)}
					{@const netValue = Number(group.net ?? 0)}
					<div class="rounded-md border border-sc-line bg-sc-panel p-3">
						<div class="flex items-center justify-between text-xs mb-2">
							<span class="font-bold text-sc-ink2">{name}</span>
							<span class={netValue >= 0 ? 'text-emerald-400' : 'text-red-400'}>
								Net {formatPct(netValue)}
							</span>
						</div>
						<div class="h-2 bg-sc-raise overflow-hidden flex">
							<div class="bg-emerald-600" style={`width: ${getExposureWidth(longValue, budget)}%;`}></div>
							<div class="bg-red-600" style={`width: ${getExposureWidth(shortValue, budget)}%;`}></div>
						</div>
						<div class="mt-2 text-[10px] text-sc-ink3 flex gap-4">
							<span>Long {formatPct(longValue)}</span>
							<span>Short {formatPct(shortValue)}</span>
						</div>
					</div>
				{/each}
			</div>
		{/if}
	</div>

</div>
