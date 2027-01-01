<script lang="ts">
	import '$lib/components/ui/workspace.css';
	import { pilot } from '$lib/stores/pilot';
	import PilotPanel from '$lib/components/portfolio/PilotPanel.svelte';
	import { goto } from '$app/navigation';
	import { accountPolicy, exchangeEquity, resettableHalt, WALLET_MAX_AGE_MS } from '$lib/utils/tradingDesk/gates';
	import { liveNetwork, exchangeLabel } from '$lib/utils/liveDashboard';
	import { onDestroy, onMount, tick } from 'svelte';
	import {
		getForvenAllTrades,
		type ForvenTrade,
		getForvenDashboard,
		getForvenRisk,
		type ForvenDashboardResponse,
		type ForvenRiskStatus,
	} from '$lib/api';
	import { reviewReset } from '$lib/stores/operatorReview';
	import { ApiError } from '$lib/api/core';
	import PortfolioPanel from '$lib/components/portfolio/PortfolioPanel.svelte';
	import LimitReview from '$lib/components/risk/LimitReview.svelte';
	import ErrorBanner from '$lib/components/ErrorBanner.svelte';
	import LoadingState from '$lib/components/LoadingState.svelte';
	import LiveNettingPanel from '$lib/components/risk/LiveNettingPanel.svelte';
	import SharedPoolSettingsPanel from '$lib/components/risk/SharedPoolSettingsPanel.svelte';
	import PaperPolicyPanel from '$lib/components/probation/PaperPolicyPanel.svelte';
	import RegimeGatePanel from '$lib/components/risk/RegimeGatePanel.svelte';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { setPageContext } from '$lib/stores/pageContext';
	import { page } from '$app/stores';
	import { usd } from '$lib/components/portfolio/display';
	import { urgent, explain, posture } from '$lib/components/portfolio/pilotDisplay';
	import LiveBudget from '$lib/components/risk/LiveBudget.svelte';
	import RiskOverview from '$lib/components/risk/RiskOverview.svelte';
	import RiskActivity from '$lib/components/risk/RiskActivity.svelte';
	import RiskPositions from '$lib/components/risk/RiskPositions.svelte';
	import RiskIcon from '$lib/components/risk/RiskIcon.svelte';
	import {
		accountReadings, activity, amount, breakerHealth, configuredCaps, distribution, paperPositionRows, scopedPositions, signedExposure, signedReadings,
		riskLink, sectionFor, type Budget, type Scope, type Section
	} from '$lib/components/risk/overview';

	let dashboard: ForvenDashboardResponse | null = null;
	let risk: ForvenRiskStatus | null = null;
	let loading = true;
	let error = '';
	let readVersion = 0;
	const maxAge = 45_000;
	let freshUntil = 0;
	let expiryTimer: ReturnType<typeof setTimeout> | undefined;
	let walletFreshUntil = Infinity;
	let walletStale = false;
	let walletTimer: ReturnType<typeof setTimeout> | undefined;
	type LimitChange = { kind: 'equity' } | { kind: 'cap' | 'clear'; strategy: string; current?: number; slice?: number };
	let limitReview: {
		accountScope: string; network: ReturnType<typeof liveNetwork>;
		change: LimitChange; mode: string; expiresAt: number;
	} | null = null;
	let realtime: RealtimeRefreshController | null = null;
	let dashboardStale = false;
	let riskStale = false;
	let lastTelemetryAt: Date | null = null;

	let paperTrades: ForvenTrade[] | null = null;
	let mounted = false;
	let scope: Scope;
	let scroller: HTMLDivElement;

	$: shared = $pilot.mode !== 'slots' && $pilot.mode !== 'compare';
	// Scope belongs to this URL. A visit to plain /risk always starts on Live.
	$: scope = $page.url.searchParams.get('scope') === 'paper' ? 'paper' : 'live';
	$: section = sectionFor($page.url);
	$: asset = portfolioLink ? '' : $page.url.searchParams.get('asset') || '';
	$: portfolioLink = $page.url.searchParams.has('portfolio') || $page.url.hash === '#portfolio';
	$: network = liveNetwork(dashboard);
	$: signed = $pilot.view && (!network || network === $pilot.view.network) ? $pilot.view : null;
	$: sharedLive = shared && scope === 'live';
	$: readOnly = sharedLive && $pilot.localNetwork && (!network || $pilot.localNetwork === network);
	$: tabs = (readOnly
		? [
			['overview', 'Overview'],
			['exposure', 'Positions & Caps'],
			['safeguards', 'Rules & Controls'],
			['activity', 'Activity']
		]
		: [
			['overview', 'Overview'],
			['exposure', 'Positions & Caps'],
			['safeguards', 'Rules & Controls']
		]) as [Section, string][];

	// Paper positions and signed pool reports do not depend on the live wallet snapshot.
	$: liveWalletMissing = !shared && scope === 'live' && walletStale;
	$: telemetryStale = dashboardStale || riskStale || liveWalletMissing;
	$: staleSources = [dashboardStale ? 'dashboard' : '', riskStale ? 'risk' : '', liveWalletMissing ? 'live wallet' : ''].filter(Boolean).join(' + ');
	$: unavailable = telemetryStale ? 'Waiting for current readings.' : dashboard?.account?.degraded && scope === 'live' && !shared
		? 'Wallet data is incomplete.' : '';
	$: livePoolActive = Boolean(risk?.portfolio_budget_live?.allocator === 'pool' || risk?.portfolio_budget_live?.shared_pool?.active);
	$: readings = sharedLive && signed ? signedReadings(signed) : shared || telemetryStale || walletStale ? [] : accountReadings(dashboard, risk);
	$: caps = !shared && !telemetryStale && !livePoolActive ? configuredCaps(risk) : [];
	$: near = readings.filter(row => row.used >= row.limit * 0.75)
		.sort((a, b) => b.used / b.limit - a.used / a.limit)[0];
	$: positions = unavailable || sharedLive ? null : scopedPositions(scope, liveBudget, paperTrades);
	$: reported = scope === 'paper' ? risk?.open_positions_paper : risk?.open_positions;
	$: countMismatch = reported != null && positions != null && reported !== positions.length;
	$: scopedOpenPositions = sharedLive ? signed?.legs.length :
		unavailable || (scope === 'live' && !liveBudget && !reported) ? undefined :
		countMismatch ? Math.max(reported ?? 0, positions?.length ?? 0) : reported ?? positions?.length;
	$: slices = sharedLive ? distribution((signed?.markets ?? []).map(m => ({
		asset: m.asset, risk: m.stress === null ? null : Number(m.stress)
	}))) : countMismatch || unavailable ? [] : distribution(positions ?? (scope === 'live' ? liveBudgetAssets.map(([asset, a]) => ({ asset, risk: a.risk_usd })) : []));
	$: events = activity(scope, sharedLive ? null : risk, signed);
	$: limitsNote = !readings.length && caps.length ? 'Configured limits · Usage unavailable' :
		sharedLive ? 'Projected loss and margin against approved limits.' :
		scope === 'paper' ? 'Live limits are shown for reference.' :
		readings.length ? usd(accountValue) + ' balance · ' + formatUsd(dailyPnlUsd) + ' today' : 'Live policy · Account checks';
	$: signedAlert = signed && (urgent(signed) || signed.state !== 'running' || !signed.active ||
		signed.blockers.length || signed.pending || signed.due_count || signed.markets.some(m => m.venue === null || (Number(m.venue) && !m.stop)));
	$: budgetAlert = shared || scope === 'paper' || telemetryStale ? '' :
		risk?.portfolio_budget_live?.available === false ? 'Live risk unavailable · ' + (risk.portfolio_budget_live.unavailable_reason || 'Incomplete evidence').replaceAll('_', ' ') :
		liveBudget?.ceiling_error || (liveBudget?.equity_available === false ? 'Equity unavailable. New live entries are blocked.' :
		liveBudget?.stops_missing ? liveBudget.stops_missing + ' open positions have no recorded stop.' :
		ceilingsMissing.length ? 'Some strategies have no position ceiling.' :
		liveBudget?.enabled === false ? 'Portfolio budget enforcement is disabled.' :
		liveBudgetRiskLimit > 0 && liveBudgetRiskUsed >= liveBudgetRiskLimit ? 'The open risk budget is fully used.' :
		countMismatch ? 'The position count differs from the risk report.' : '');
	$: heading = scope === 'paper' ? telemetryStale ? 'Paper readings unavailable' : 'Paper risk · Simulated funds' :
		tradingAllowed === false && !sharedLive ? haltBannerTitle :
		sharedLive && signed ? signedAlert ? 'Shared capital · Review required' : 'Shared capital · ' + posture[signed.state] :
		telemetryStale ? 'Trading status unknown' :
		!shared && dashboard?.account?.source === 'paper' && !readings.length && caps.length ? 'Simulated account' :
		tradingAllowed === null ? 'Trading status unknown' :
		!shared && !readings.length ? 'Risk readings incomplete' :
		budgetAlert ? 'Live risk needs review' :
		near ? near.name + (near.used >= near.limit ? ' at limit' : ' near limit') :
		dashboard?.account?.source === 'paper' ? 'Simulated account' : 'All clear — trading active';
	$: reason = scope === 'paper'
		? 'Each strategy has its own $10,000 sandbox. The live kill switch does not pause paper trading. A stopped scanner or paused paper strategy can still prevent entries.'
		: sharedLive && signed
		? signed.incident || signed.blockers[0] ? explain(signed.incident || signed.blockers[0]) :
			signedAlert ? 'Check pending entries, exits and protection.' : signed.legs.length + ' strategy positions · ' + usd(signed.equity) + ' equity'
		: tradingAllowed === false ? tradingReason : telemetryStale ? 'Current account checks are unavailable.' :
		budgetAlert || (tradingAllowed === null ? 'Check the wallet, network and account safeguards.' :
		!shared && !readings.length ? 'Check equity balances and current limits.' :
		near ? 'Review the current usage and remaining room below.' : dashboard?.account?.source === 'paper' ? 'Viewing live limits with a simulated balance.' : 'All account limits are healthy. Every new order is checked automatically before opening.');
	$: critical = (!sharedLive && tradingAllowed === false) || !!(sharedLive && signed && urgent(signed));
	$: caution = !critical && (sharedLive ? !!signedAlert : tradingAllowed === null || !!near || !!budgetAlert || (!shared && !readings.length));
	$: stamp = sharedLive ? signed ? new Date(signed.at_ms) : null : lastTelemetryAt;

	$: healthPills = (() => {
		if (telemetryStale || sharedLive) return [] as { text: string; tone: 'ok' | 'warn' | 'bad' | 'muted' }[];
		const pills: { text: string; tone: 'ok' | 'warn' | 'bad' | 'muted' }[] = [];
		if (circuitBreakers.length > 0) {
			const worst = circuitBreakers.map(cb => breakerHealth(cb.state));
			const hasBad = worst.some(w => w.tone === 'bad');
			const hasWarn = worst.some(w => w.tone === 'warn');
			const allOk = worst.every(w => w.tone === 'ok');
			pills.push({
				text: hasBad ? 'Exchange connection issue' : hasWarn ? 'Exchange recovering' : allOk ? 'Exchange connected' : 'Exchange checking',
				tone: hasBad ? 'bad' : hasWarn ? 'warn' : allOk ? 'ok' : 'muted'
			});
		}
		if (scope === 'live' && positions && positions.length > 0) {
			const missingStops = positions.filter(p => !p.stop).length;
			pills.push({
				text: missingStops > 0 ? `${missingStops} ${missingStops === 1 ? 'position' : 'positions'} missing stop` : `${positions.length}/${positions.length} stops active`,
				tone: missingStops > 0 ? 'warn' : 'ok'
			});
		}
		if (scope === 'live' && liquidityGuard) {
			pills.push({
				text: liquidityGuard.enabled ? 'Order book guard: On' : 'Order book guard: Off',
				tone: liquidityGuard.enabled ? 'ok' : 'warn'
			});
		}
		if (risk?.regime_gate?.mode) {
			const modeLabel = risk.regime_gate.mode === 'enforce' ? 'Blocking' : risk.regime_gate.mode === 'observe' ? 'Watching' : 'Off';
			pills.push({
				text: `Market filter: ${modeLabel}`,
				tone: risk.regime_gate.mode === 'enforce' ? 'ok' : 'muted'
			});
		}
		return pills;
	})();

	$: if (!loading) {
		setPageContext({ summary: 'Risk · ' + scope + ' · ' + section + ' · ' + heading, data: {
			trading_allowed: sharedLive || scope === 'paper' ? null : tradingAllowed,
			kill_switch_active: killSwitchActive, daily_loss_halt: dailyLossHalt,
			drawdown_pct: !shared && readings.length ? Number((currentDrawdown * 100).toFixed(2)) : null,
			daily_loss_pct: !shared && readings.length ? Number((dailyLoss * 100).toFixed(2)) : null,
			open_positions: scopedOpenPositions ?? null
		}});
	}

	function setScope(next: Scope) {
		if (next !== scope) void goto(riskLink(next, section), { replaceState: true, keepFocus: true, noScroll: true });
	}

	let paperVersion = 0;
	async function loadPaper(scope: Scope) {
		const version = ++paperVersion;
		if (scope !== 'paper') { paperTrades = null; return; }
		try {
			const result = await getForvenAllTrades({ execution_type: 'paper', status: 'OPEN', limit: 1000 });
			if (version === paperVersion) paperTrades = paperPositionRows(result);
		} catch {
			if (version === paperVersion) paperTrades = null;
		}
	}
	$: if (mounted) void loadPaper(scope);
	$: if (mounted) void followSection($page.url, loading, shared);

	async function followSection(url: URL, pending: boolean, sharedMode: boolean) {
		await tick();
		if (!scroller) return;
		const target = url.hash.slice(1);
		if (!target) scroller.scrollTop = 0;
		else if (!pending && (!sharedMode || target === 'portfolio') &&
			['limits', 'budget', 'liquidity', 'netting', 'regime', 'correlations', 'portfolio', 'allocation-receipt', 'pool-paper'].includes(target)) {
			document.getElementById(target)?.scrollIntoView({ block: 'start' });
		}
	}

	$: limits = risk?.limits ?? {};
	$: portfolio = (scope === 'paper' ? risk?.portfolio_paper : risk?.portfolio) ?? {};
	$: groups = portfolio?.groups ?? {};
	$: accountValue = Number(dashboard?.account?.accountValue ?? dashboard?.daily_risk?.current_equity ?? 0);
	$: highWaterMark = Number(risk?.high_water_mark ?? dashboard?.risk?.high_water_mark ?? 0);
	$: dailyStartEquity = Number(risk?.daily_start_equity ?? dashboard?.daily_risk?.start_equity ?? 0);
	$: currentDrawdown = highWaterMark > 0 ? Math.max(0, (highWaterMark - accountValue) / highWaterMark) : 0;
	$: dailyLoss = dailyStartEquity > 0 ? Math.max(0, (dailyStartEquity - accountValue) / dailyStartEquity) : 0;
	$: dailyPnlUsd = dailyStartEquity > 0 ? accountValue - dailyStartEquity : 0;
	$: dailyPnlPct = dailyStartEquity > 0 ? (dailyPnlUsd / dailyStartEquity) * 100 : 0;
	$: paperPerTradeRisk = risk?.current_per_trade_risk_paper;
	$: paperNetRisk = risk?.portfolio_paper?.total_net_risk;
	$: paperScaleBase = Math.max(
		0.0001,
		...Object.values(groups).map(
			(group) => Number(group.gross_long ?? 0) + Number(group.gross_short ?? 0)
		)
	);
	$: policy = accountPolicy(dashboard, risk);
	$: tradingAllowed = (telemetryStale || walletStale || sharedLive) && policy !== false ? null : policy;
	$: canReset = !telemetryStale && !walletStale && resettableHalt(dashboard, risk);
	$: canAdjustLimits = !shared && scope === 'live' && !telemetryStale && !!dashboard?.account?.account_scope
		&& exchangeEquity(dashboard, Date.now()) !== null;
	$: reviewValid = !!limitReview && canAdjustLimits && limitReview.mode === $pilot.mode
		&& limitReview.accountScope === dashboard?.account?.account_scope && limitReview.network === network
		&& unchangedLimit(limitReview.change, liveBudget);
	$: tradingReason = tradingAllowed !== true && dashboard?.trading_reason === 'OK' ? 'Check the current account safeguards.' : dashboard?.trading_reason || (tradingAllowed === true ? 'OK' : 'Check account status');
	$: killSwitchActive = Boolean(risk?.kill_switch_active || dashboard?.risk?.kill_switch_active);
	$: dailyLossHalt = Boolean(risk?.daily_loss_halt || dashboard?.risk?.daily_loss_halt);
	$: systemPaused = Boolean(dashboard?.paused || risk?.system_paused);
	$: haltBannerTitle = killSwitchActive
		? 'Kill Switch Active'
		: dailyLossHalt
			? 'Daily Loss Halt Active'
			: systemPaused
				? 'System Paused'
				: 'Trading Halted';
	$: recovery = dashboard?.recovery ?? null;
	$: recoveryActive = Boolean(recovery?.active || risk?.recovery_active);
	$: recoverySummary = recovery?.summary || risk?.recovery_summary || '';
	$: recoveryRequiresOperator = Boolean(recovery?.requires_operator || risk?.recovery_requires_operator);

	$: liveBudget = telemetryStale || walletStale || shared || dashboard?.account?.degraded || risk?.portfolio_budget_live?.available === false ? null : risk?.portfolio_budget_live ?? null;
	$: liveBudgetRiskUsed = livePoolActive
		? Number(liveBudget?.shared_pool?.normal_risk_used_usd ?? liveBudget?.shared_pool?.total_risk_used_usd ?? NaN)
		: Number(liveBudget?.total_open_risk_usd ?? NaN);
	$: liveBudgetRiskLimit = Number(liveBudget?.total_open_risk_limit_usd ?? 0);
	$: liveBudgetAssets = Object.entries(liveBudget?.per_asset ?? {});
	$: capitalSlice = liveBudget?.capital_slice ?? null;
	$: sliceUnavailable = Boolean(capitalSlice && !capitalSlice.slice_usd);
	$: ceilingsMissing = sliceUnavailable ? (liveBudget?.ceilings_missing ?? []) : [];
	$: liquidityGuard = telemetryStale ? null : risk?.liquidity_guard_live ?? null;
	$: liquidityDecisions = liquidityGuard?.recent_decisions ?? [];

	$: circuitBreakers = dashboard?.circuit_breakers
		? [
				{ label: 'Price feed', state: dashboard.circuit_breakers.hl_price },
				{ label: 'Order routing', state: dashboard.circuit_breakers.hl_trade },
				{ label: 'Account sync', state: dashboard.circuit_breakers.hl_account },
			].filter((cb) => cb.state)
		: [];

	function formatBudgetUsd(value: number): string {
		return usd(Math.abs(value));
	}

	function formatPct(value: number): string {
		return `${(value * 100).toFixed(2)}%`;
	}

	function formatUsd(value: number): string {
		return `${value >= 0 ? '+' : '-'}$${Math.abs(value).toFixed(2)}`;
	}

	function getExposureWidth(value: number, budget: number): number {
		if (!(budget > 0)) return 0;
		return Math.min(100, (Math.abs(value) / budget) * 100);
	}

	async function loadRiskData() {
		const read = ++readVersion;
		const requestedAt = Date.now();
		if (!loading && scope === 'paper') void loadPaper(scope);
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
			if (dashboardResult.status === 'rejected' && accessDenied(dashboardResult.reason)) dashboard = null;
		}

		if (riskResult.status === 'fulfilled' && riskResult.value) {
			risk = riskResult.value;
			riskStale = false;
		} else {
			riskStale = true;
			if (riskResult.status === 'rejected' && accessDenied(riskResult.reason)) risk = null;
		}

		clearTimeout(expiryTimer);
		clearTimeout(walletTimer);
		freshUntil = requestedAt + maxAge;
		walletFreshUntil = Infinity;
		walletStale = false;
		if (!dashboardStale && !riskStale) {
			const account = dashboard?.account;
			const currentNetwork = liveNetwork(dashboard);
			if (risk?.recovery_network && currentNetwork && risk.recovery_network !== currentNetwork) {
				walletStale = true;
				error = 'The risk report and wallet network disagree. Refresh before changing limits.';
			}
			if (['exchange', 'books_only', 'books_aggregate'].includes(account?.source ?? '')) {
				walletFreshUntil = Date.parse(account?.synced_at ?? '') + WALLET_MAX_AGE_MS;
				const walletRemaining = walletFreshUntil - Date.now();
				if (walletRemaining <= 0 || exchangeEquity(dashboard, Date.now()) === null) walletStale = true;
				else walletTimer = setTimeout(() => { walletStale = true; }, walletRemaining);
			}
		}
		const remaining = freshUntil - Date.now();
		if (remaining <= 0) markOverdue();
		if (dashboardStale && riskStale) error = 'Risk telemetry unavailable.';
		if (!dashboardStale && !riskStale) {
			lastTelemetryAt = new Date(requestedAt);
			expiryTimer = setTimeout(markOverdue, remaining);
		}

		loading = false;
	}

	function markOverdue(): void {
		dashboardStale = true;
		riskStale = true;
	}

	function accessDenied(error: unknown): boolean {
		return error instanceof ApiError && [401, 403].includes(error.status);
	}

	function unchangedLimit(change: LimitChange, budget: Budget | null): boolean {
		if (change.kind === 'equity') return true;
		if (!budget || budget.ceiling_error) return false;
		const row = budget.strategy_sizing?.find(item => item.strategy_id === change.strategy);
		if (!row) return change.kind === 'cap' && change.current == null && !!budget.ceilings_missing?.includes(change.strategy);
		return (row.manual_usd ?? undefined) === change.current && (change.kind !== 'clear' || row.mode === 'manual');
	}

	function requestLimit(kind: 'equity' | 'cap' | 'clear', strategy = '', current?: number): void {
		const accountScope = dashboard?.account?.account_scope;
		if (shared || limitReview || !canAdjustLimits || !accountScope || Date.now() >= freshUntil || exchangeEquity(dashboard, Date.now()) === null) {
			error = 'Refresh Risk and check the live wallet before changing these limits.';
			return;
		}
		limitReview = {
			accountScope, network: liveNetwork(dashboard),
			mode: $pilot.mode, expiresAt: Date.now() + maxAge,
			change: kind === 'equity' ? { kind } : { kind, strategy, current, slice: capitalSlice?.slice_usd ?? undefined },
		};
	}

	onMount(() => {
		mounted = true;
		void loadRiskData();
		window.addEventListener('forven:risk-action', loadRiskData);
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
		paperVersion++;
		clearTimeout(expiryTimer);
		clearTimeout(walletTimer);
		realtime?.stop();
		realtime = null;
	});
</script>

<svelte:head>
	<title>Risk | Forven</title>
	<meta name="description" content="Monitor drawdown, kill-switch state, and live portfolio risk guardrails." />
</svelte:head>

{#if limitReview}
	<LimitReview accountScope={limitReview.accountScope} network={limitReview.network} change={limitReview.change}
		valid={reviewValid} expiresAt={Math.min(limitReview.expiresAt, freshUntil, walletFreshUntil)}
		dismiss={() => limitReview = null} refresh={() => void loadRiskData()} />
{/if}

{#snippet usage(used: number, limit: number)}
	{#if Number.isFinite(used) && Number.isFinite(limit) && limit > 0}
		<div class="usage" aria-hidden="true">
			<span class:near={used >= limit * .75} class:full={used >= limit}
				style:width={Math.min(100, Math.max(0, used / limit * 100)) + '%'}></span>
		</div>
	{/if}
{/snippet}

<div class="h-full overflow-y-auto" bind:this={scroller}>
<div class="risk-shell" data-testid="risk-page">
	<header class="flex flex-wrap items-center gap-3">
		<h1 class="flex items-center gap-2 text-[24px] font-semibold tracking-tight text-sc-ink">
			<svg width="23" height="23" viewBox="0 0 24 24" class="text-sc-accent" fill="currentColor" aria-hidden="true">
				<path d="M2 2h21l-3 5H2zm0 8h15l-3 5H2zm0 8h9l-3 5H2z" />
			</svg>
			Risk
		</h1>
		<div class="scope flex gap-1 rounded-lg border border-sc-line2 bg-sc-panel p-1" role="group" aria-label="risk scope">
			<button type="button" aria-pressed={scope === 'live'} on:click={() => setScope('live')}>Live</button>
			<button type="button" aria-pressed={scope === 'paper'} on:click={() => setScope('paper')}>Paper</button>
		</div>
		<span class="context inline-flex items-center gap-1.5 text-xs text-sc-ink2">
			<span class="inline-block size-2 shrink-0 rounded-full {critical ? 'bg-red-400' : caution ? 'bg-amber-400' : 'bg-emerald-400'}" aria-hidden="true"></span>
			{scope === 'paper' ? 'Simulated · Separate balances' : exchangeLabel(sharedLive ? signed?.network ?? $pilot.localNetwork ?? network : network)}
		</span>
		<div class="work-actions ml-auto">
			<a class="work-button" href={scope === 'paper' ? '/paper-trades' : '/live-trades'}>{scope === 'paper' ? 'Paper desk' : 'Live desk'} ↗</a>
			<a class="work-button" href="/settings#trading" aria-label="Trading settings">
				<RiskIcon name="sliders" size={14} /><span>Limits</span>
			</a>
		</div>
	</header>

	{#if !sharedLive || signed || readOnly}
		<div class="navigation flex flex-wrap items-center justify-between gap-2 border-b border-sc-line2">
			<nav aria-label="Risk sections">
				{#each tabs as [key, name]}
					<a aria-current={key === section ? 'page' : undefined} href={riskLink(scope, key)}>
						<span>{name}</span>
						{#if key === 'exposure' && scopedOpenPositions != null}
							<span class="tab-count">{scopedOpenPositions}</span>
						{/if}
					</a>
				{/each}
			</nav>
			{#if !readOnly}
				<div class="flex items-center gap-1.5 py-1 text-xs text-sc-ink3">
					<RiskIcon name="clock" size={13} />
					{sharedLive ? 'Signed report' : telemetryStale ? 'Last full update' : 'Updated'} {stamp?.toLocaleTimeString() ?? '—'}
				</div>
			{/if}
		</div>
	{/if}

	{#if error}<ErrorBanner message={error} tone="error" />{/if}
	{#if telemetryStale}
		<div role="status" class="rounded-lg border border-amber-900 bg-amber-950/20 p-3 text-xs text-amber-200">
			{staleSources} unavailable. Previous readings may be out of date.
			<button type="button" class="ml-1 underline" on:click={loadRiskData}>Retry</button>
		</div>
	{/if}

	{#if loading && !sharedLive}
		<LoadingState message="Loading risk readings…" />
	{:else if sharedLive && !signed}
		{#if tradingAllowed === false}
			<p role="alert" class="rounded-lg border border-red-800 bg-red-950/20 p-3 text-red-300">{haltBannerTitle} · {tradingReason}</p>
		{/if}
		<div id="portfolio"><PilotPanel {network} view={portfolioLink ? 'all' : section} {asset} /></div>
	{:else}
		{#if sharedLive && tradingAllowed === false}
			<p role="alert" class="rounded-lg border border-amber-800 bg-amber-950/20 p-3 text-amber-300">Local controls · {haltBannerTitle} · {tradingReason}</p>
		{/if}

		<!-- Safety Status Strip -->
		<section class="status" class:critical class:caution aria-label="Trading status">
			<span class="emblem"><RiskIcon name={critical ? 'halt' : caution ? 'warning' : 'check'} size={22} /></span>
			<div class="min-w-0 flex-1">
				<h2 class="text-[17px] font-semibold tracking-tight text-sc-ink" aria-live="polite">{heading}</h2>
				<p class="mt-0.5 text-xs text-sc-ink2">
					{reason}
					{#if scope === 'paper' && tradingAllowed === false}
						<span class="mt-1 block text-red-300">Live account · {haltBannerTitle} · {tradingReason}</span>
					{/if}
					{#if killSwitchActive && risk?.kill_switch_triggered_at}
						Triggered at {new Date(risk.kill_switch_triggered_at).toLocaleString()}.
					{/if}
				</p>
				{#if healthPills.length > 0}
					<div class="mt-2 flex flex-wrap gap-1.5">
						{#each healthPills as pill}
							<span class="health-pill {pill.tone}">{pill.text}</span>
						{/each}
					</div>
				{/if}
			</div>
			{#if canReset && !shared}
				<button type="button" class="terminal-button shrink-0" on:click={() => reviewReset(dashboard, risk)}>{scope === 'paper' ? 'Review live halt reset' : 'Reset Trading Halt'}</button>
			{:else if tradingAllowed === false && !sharedLive}
				<a class="terminal-button shrink-0" href="/diagnostics">Review diagnostics</a>
			{:else if budgetAlert && section !== 'exposure' && liveBudget}
				<a class="terminal-button shrink-0" href="/risk?scope=live#budget">Review budget</a>
			{/if}
		</section>

		{#if budgetAlert && reason !== budgetAlert}
			<p class="text-xs text-amber-300">
				{budgetAlert}
				{#if liveBudget}<a class="ml-1 underline" href="/risk?scope=live#budget">Review budget</a>{/if}
			</p>
		{/if}

		{#if recoveryActive || recoveryRequiresOperator}
			<div class="rounded-xl border p-4 {recoveryRequiresOperator ? 'border-red-800 bg-red-950/20' : 'border-yellow-700/60 bg-yellow-950/10'}">
				<div class="flex flex-wrap items-center gap-2">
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
					<div class="mt-1 text-xs {recoveryRequiresOperator ? 'text-red-200/90' : 'text-yellow-100/90'}">{recoverySummary}</div>
				{/if}
				<div class="mt-2 flex flex-wrap gap-4 text-[11px] text-sc-ink2">
					<span>Positions: <span class="text-sc-ink">{recovery?.position_count ?? 'Unknown'}</span></span>
					<span>Discrepancies: <span class="text-sc-ink">{recovery?.discrepancy_count ?? 'Unknown'}</span></span>
					<span>Open orders: <span class="text-sc-ink">{recovery?.open_order_count ?? 'Unknown'}</span></span>
					{#if recovery?.last_checked_at}
						<span>Checked: <span class="text-sc-ink">{new Date(recovery.last_checked_at).toLocaleString()}</span></span>
					{/if}
				</div>
			</div>
		{/if}

		{#if !shared && scope === 'live' && section !== 'safeguards'}
			<LiveNettingPanel alertsOnly />
		{/if}

		{#if section === 'overview'}
			<!-- 4 Plain-English Key Numbers (hidden when stale or incomplete) -->
			{#if !telemetryStale && !unavailable && !shared && scope === 'live' && readings.length > 0}
				{@const dailyRow = readings[0]}
				{@const ddRow = readings[1]}
				{@const hasOpenRisk = Boolean(liveBudget && amount(liveBudgetRiskUsed) && liveBudgetRiskLimit > 0)}
				{@const openRiskRoom = hasOpenRisk ? Math.max(0, liveBudgetRiskLimit - liveBudgetRiskUsed) : 0}
				<section class="kpi-grid" aria-label="Key risk numbers">
					<div class="kpi">
						<span class="kpi-label">Account Balance</span>
						<strong class="kpi-val">{usd(accountValue)}</strong>
						<span class="kpi-sub">
							{#if dailyStartEquity > 0}
								<span class={dailyPnlUsd >= 0 ? 'text-emerald-400' : 'text-red-400'}>
									{formatUsd(dailyPnlUsd)} ({dailyPnlPct >= 0 ? '+' : ''}{dailyPnlPct.toFixed(2)}%)
								</span> today
							{:else}
								Day start unavailable
							{/if}
						</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">At Risk Right Now</span>
						<strong class="kpi-val {hasOpenRisk && liveBudgetRiskUsed >= liveBudgetRiskLimit * 0.8 ? 'text-amber-300' : ''}">
							{hasOpenRisk ? usd(liveBudgetRiskUsed) : 'Unverified'}
						</strong>
						<span class="kpi-sub">
							{#if hasOpenRisk && accountValue > 0}
								{formatPct(liveBudgetRiskUsed / accountValue)} · {usd(openRiskRoom)} left
							{:else}
								Check live budget
							{/if}
						</span>
						{#if hasOpenRisk}{@render usage(liveBudgetRiskUsed, liveBudgetRiskLimit)}{/if}
					</div>
					<div class="kpi">
						<span class="kpi-label">Daily Loss Used</span>
						<strong class="kpi-val {dailyRow.used >= dailyRow.limit ? 'text-red-400' : dailyRow.used >= dailyRow.limit * 0.75 ? 'text-amber-300' : dailyRow.used === 0 ? 'text-emerald-400' : ''}">
							{usd(dailyRow.used)}
						</strong>
						<span class="kpi-sub">
							{dailyRow.limit > 0 ? Math.round((dailyRow.used / dailyRow.limit) * 100) : 0}% of {usd(dailyRow.limit)} limit
						</span>
						{@render usage(dailyRow.used, dailyRow.limit)}
					</div>
					<div class="kpi">
						<span class="kpi-label">Drop From Peak</span>
						<strong class="kpi-val {ddRow.used >= ddRow.limit * 0.75 ? 'text-amber-300' : ''}">
							{formatPct(currentDrawdown)}
						</strong>
						<span class="kpi-sub">
							{usd(ddRow.used)} below {usd(highWaterMark)} peak
						</span>
						{@render usage(ddRow.used, ddRow.limit)}
					</div>
				</section>
			{:else if !telemetryStale && !sharedLive && scope === 'paper'}
				<section class="kpi-grid" aria-label="Paper risk summary">
					<div class="kpi">
						<span class="kpi-label">Sandbox Balance</span>
						<strong class="kpi-val">$10,000</strong>
						<span class="kpi-sub">Per active strategy</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">Open Paper Trades</span>
						<strong class="kpi-val">{scopedOpenPositions ?? '—'}</strong>
						<span class="kpi-sub">Simulated positions</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">Largest Trade Risk</span>
						<strong class="kpi-val">{amount(paperPerTradeRisk) ? formatPct(paperPerTradeRisk) : 'unverified'}</strong>
						<span class="kpi-sub">Of $10k sandbox</span>
					</div>
					{#if !shared}
						<div class="kpi">
							<span class="kpi-label">Live account · reference</span>
							<strong class="kpi-val {tradingAllowed === false ? 'text-red-400' : tradingAllowed === true ? 'text-emerald-400' : ''}">
								{tradingAllowed === false ? 'Halted' : tradingAllowed === true ? 'Clear' : 'Checking'}
							</strong>
							<span class="kpi-sub">Live orders only</span>
						</div>
					{/if}
				</section>
			{:else if sharedLive && signed}
				<section class="kpi-grid" aria-label="Shared account summary">
					<div class="kpi">
						<span class="kpi-label">Shared Equity</span>
						<strong class="kpi-val">{usd(signed.equity)}</strong>
						<span class="kpi-sub">Verified signed report</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">Available Collateral</span>
						<strong class="kpi-val">{usd(signed.available)}</strong>
						<span class="kpi-sub">Unreserved margin</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">Strategy Positions</span>
						<strong class="kpi-val">{signed.legs.length}</strong>
						<span class="kpi-sub">Across {signed.roster.length} strategies</span>
					</div>
					<div class="kpi">
						<span class="kpi-label">Pending Exits</span>
						<strong class="kpi-val {signed.due_count ? 'text-amber-300' : ''}">{signed.due_count}</strong>
						<span class="kpi-sub">Queued closes</span>
					</div>
				</section>
			{/if}

			<RiskOverview
				{scope}
				{slices}
				positions={scopedOpenPositions}
				positionDetails={positions}
				stopsMissing={liveBudget?.stops_missing ?? 0}
				{readings}
				signed={sharedLive}
				exchangeExposure={signedExposure(signed)}
				{unavailable}
				{limitsNote}
				{caps}
				showLimits={!shared || sharedLive}
			/>
			<RiskActivity {scope} {events} compact stale={!sharedLive && telemetryStale} />
		{:else if sharedLive}
			<div id="portfolio">
				<PilotPanel {network} view={portfolioLink ? 'all' : section} {asset} />
			</div>
		{:else if section === 'activity'}
			<RiskActivity {scope} {events} compact={false} stale={telemetryStale} />
			<a class="text-xs font-medium text-sc-accent hover:underline" href={riskLink(scope, 'safeguards')}>Review rules and market checks →</a>
		{:else if section === 'exposure'}
			{#if scope === 'live' && portfolioLink}
				<a class="text-xs font-medium text-sc-accent hover:underline" href={riskLink(scope, 'exposure')}>← Positions, budget and grouped exposure</a>
				<PortfolioPanel {network} shared={livePoolActive} />
			{:else}
				<RiskPositions {scope} {positions} {asset} count={scopedOpenPositions} />

				{#if !unavailable && portfolio.groups}
					<section class="rounded-xl border border-sc-line bg-sc-panel p-[var(--space)] space-y-3">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<div>
								<h2 id="correlations" class="scroll-mt-8 text-[15px] font-semibold text-sc-ink">
									Grouped Exposure
									<span class="ml-2 rounded border px-1.5 py-0.5 text-[9px] font-medium tracking-wider {scope === 'live' ? 'border-amber-500/40 text-amber-300' : 'border-sc-line2 text-sc-ink2'}">{scope.toUpperCase()}</span>
								</h2>
								<p class="mt-0.5 text-xs text-sc-ink3">
									{scope === 'paper'
										? `Informational — risk fractions across each strategy's $10k sandbox. Net ${amount(paperNetRisk) ? formatPct(paperNetRisk) : 'unverified'} · largest single position ${amount(paperPerTradeRisk) ? formatPct(paperPerTradeRisk) : 'unverified'}.`
										: 'Coins that move together share a combined cap so one market drop does not hit twice.'}
								</p>
							</div>
							<span class="text-xs text-sc-ink3">{scopedOpenPositions ?? 'Unknown'} open position{scopedOpenPositions === 1 ? '' : 's'}</span>
						</div>

						{#if Object.entries(groups).length === 0}
							<p class="text-xs text-sc-ink3">No active position groups.</p>
						{:else}
							<div class="grid gap-2.5 sm:grid-cols-2">
								{#each Object.entries(groups) as [name, group]}
									{@const budget = scope === 'paper' ? paperScaleBase : Number(limits.portfolio_budget)}
									{@const longValue = Number(group.gross_long ?? 0)}
									{@const shortValue = Number(group.gross_short ?? 0)}
									{@const netValue = Number(group.net ?? 0)}
									<div class="rounded-lg border border-sc-line bg-sc-panel2 p-3">
										<div class="mb-2 flex items-center justify-between text-xs">
											<span class="font-semibold text-sc-ink">{name}</span>
											<span class="font-medium {netValue >= 0 ? 'text-emerald-400' : 'text-red-400'}">
												Net {formatPct(netValue)}
											</span>
										</div>
										<div class="flex h-2 overflow-hidden rounded-full bg-sc-line">
											<div class="bg-emerald-500" style={`width: ${getExposureWidth(longValue, budget)}%;`}></div>
											<div class="bg-red-500" style={`width: ${getExposureWidth(shortValue, budget)}%;`}></div>
										</div>
										<div class="mt-2 flex gap-4 text-[11px] text-sc-ink3">
											<span>Long {formatPct(longValue)}</span>
											<span>Short {formatPct(shortValue)}</span>
										</div>
									</div>
								{/each}
							</div>
						{/if}
					</section>
				{/if}

				{#if scope === 'live' && liveBudget}
					<LiveBudget budget={liveBudget} {canAdjustLimits} {requestLimit} retry={loadRiskData} />
				{/if}
			{/if}
		{:else}
			<!-- RULES & CONTROLS TAB -->
			<div class="rules-grid" class:single={scope !== 'live'}>
				<div id="regime" class="scroll-mt-6 min-w-0">
					<RegimeGatePanel gate={riskStale ? null : risk?.regime_gate} {scope} on:changed={() => loadRiskData()} />
				</div>

				{#if scope === 'live'}
					<section id="liquidity" class="scroll-mt-6 flex min-w-0 flex-col gap-3 rounded-xl border border-sc-line bg-sc-panel p-[var(--space)]">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h2 class="text-[15px] font-semibold text-sc-ink">Liquidity Guard</h2>
							<div class="flex items-center gap-2">
								<span class="rounded-full border px-2 py-0.5 text-[11px] font-medium {liquidityGuard?.enabled ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300' : 'border-amber-500/35 bg-amber-500/10 text-amber-300'}">
									{liquidityGuard?.enabled ? 'Enforcing' : liquidityGuard?.enabled === false ? 'Disabled' : 'Unavailable'}
								</span>
								<a href="/settings#trading/risk.live_liquidity_guard_enabled" class="text-xs font-medium text-sc-accent hover:underline">Edit limits</a>
							</div>
						</div>
						<p class="text-xs text-sc-ink3">
							Checks order book depth and spreads before opening a live trade so orders avoid bad fills. Never blocks closing a position.
						</p>
						{#if liquidityGuard?.limits}
							<div class="grid grid-cols-2 gap-2 text-xs">
								<div class="rounded-lg bg-sc-panel2 px-3 py-2">
									<div class="text-[11px] text-sc-ink3">Min 24h volume</div>
									<div class="mt-0.5 font-semibold text-sc-ink">{formatBudgetUsd(Number(liquidityGuard.limits.live_min_daily_volume_usd ?? 0))}</div>
								</div>
								<div class="rounded-lg bg-sc-panel2 px-3 py-2">
									<div class="text-[11px] text-sc-ink3">Max bid/ask spread</div>
									<div class="mt-0.5 font-semibold text-sc-ink">{Number(liquidityGuard.limits.live_max_spread_bps ?? 0)} bps</div>
								</div>
								<div class="rounded-lg bg-sc-panel2 px-3 py-2">
									<div class="text-[11px] text-sc-ink3">Max price impact</div>
									<div class="mt-0.5 font-semibold text-sc-ink">{Number(liquidityGuard.limits.live_max_price_impact_bps ?? 0)} bps</div>
								</div>
								<div class="rounded-lg bg-sc-panel2 px-3 py-2">
									<div class="text-[11px] text-sc-ink3">Max book share ({Number(liquidityGuard.limits.live_book_depth_window_bps ?? 0)} bps)</div>
									<div class="mt-0.5 font-semibold text-sc-ink">{Number(liquidityGuard.limits.live_max_book_participation_pct ?? 0)}%</div>
								</div>
							</div>
						{/if}
						{#if liquidityDecisions.length > 0}
							<div class="pt-1">
								<div class="mb-1.5 text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3">Recent order checks</div>
								<div class="space-y-1.5">
									{#each liquidityDecisions.slice(0, 6) as decision}
										<div class="flex items-center gap-2 rounded-lg bg-sc-panel2 px-2.5 py-1.5 text-xs">
											<span class="rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase {decision.allowed ? 'bg-emerald-500/15 text-emerald-300' : 'bg-red-500/15 text-red-300'}">
												{decision.allowed ? 'Pass' : 'Block'}
											</span>
											<span class="font-semibold text-sc-ink">{decision.asset}</span>
											<span class="text-[10px] uppercase text-sc-ink3">{decision.side}</span>
											<span class="truncate text-sc-ink3" title={decision.reason}>{decision.reason}</span>
										</div>
									{/each}
								</div>
							</div>
						{:else}
							<p class="text-xs text-sc-ink3">No live orders checked since the backend started.</p>
						{/if}
					</section>
				{/if}
			</div>

			{#if !shared && scope === 'live'}
				<section id="limits" class="scroll-mt-6 grid gap-3.5 rounded-xl border border-sc-line bg-sc-panel p-[var(--space)]">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<div>
							<h2 class="text-[15px] font-semibold text-sc-ink">Connection health &amp; balance baselines</h2>
							<p class="mt-0.5 text-xs text-sc-ink3">Daily loss and drawdown are measured from these starting snapshots. Reset after depositing or withdrawing funds.</p>
						</div>
						<button
							type="button"
							disabled={!canAdjustLimits}
							class="terminal-button"
							title="Reset the peak balance and daily starting balance from a fresh wallet read"
							on:click={() => requestLimit('equity')}
						>Reset baselines</button>
					</div>

					{#if circuitBreakers.length > 0}
						<div class="grid gap-2 sm:grid-cols-3">
							{#each circuitBreakers as cb}
								{@const health = breakerHealth(cb.state)}
								<div class="flex items-center gap-2.5 rounded-lg bg-sc-panel2 px-3 py-2.5">
									<span class="size-2 shrink-0 rounded-full {health.tone === 'ok' ? 'bg-emerald-400' : health.tone === 'warn' ? 'bg-amber-400' : health.tone === 'bad' ? 'bg-red-400' : 'bg-sc-ink3'}"></span>
									<div>
										<div class="text-xs font-semibold text-sc-ink">{cb.label}</div>
										<div class="text-[11px] {health.tone === 'ok' ? 'text-emerald-300' : health.tone === 'warn' ? 'text-amber-300' : health.tone === 'bad' ? 'text-red-300' : 'text-sc-ink3'}">{health.text}</div>
									</div>
								</div>
							{/each}
						</div>
					{/if}

					{#if readings.length || canAdjustLimits}
						<div class="grid gap-2.5 sm:grid-cols-3">
							<div class="rounded-lg bg-sc-panel2 px-3 py-2.5">
								<div class="text-[11px] text-sc-ink3">Peak balance (all-time high)</div>
								<div class="mt-0.5 text-sm font-semibold text-sc-ink">{highWaterMark > 0 ? usd(highWaterMark) : 'Unavailable'}</div>
							</div>
							<div class="rounded-lg bg-sc-panel2 px-3 py-2.5">
								<div class="text-[11px] text-sc-ink3">Starting balance today</div>
								<div class="mt-0.5 text-sm font-semibold text-sc-ink">{dailyStartEquity > 0 ? usd(dailyStartEquity) : 'Unavailable'}</div>
							</div>
							<div class="rounded-lg bg-sc-panel2 px-3 py-2.5">
								<div class="text-[11px] text-sc-ink3">Today’s P&amp;L</div>
								<div class="mt-0.5 text-sm font-semibold {dailyPnlUsd >= 0 ? 'text-emerald-400' : 'text-red-400'}">
									{dailyStartEquity > 0 ? formatUsd(dailyPnlUsd) : 'Unavailable'}
								</div>
							</div>
						</div>
					{:else}
						<p class="text-xs text-sc-ink3">Complete account and risk readings are required to review baselines.</p>
					{/if}

					<div class="flex flex-wrap gap-x-5 gap-y-2 text-xs font-medium">
						{#if !canAdjustLimits}
							<a href="/settings#trading" class="text-sc-accent hover:underline">Verify a live wallet to adjust caps and balance baselines →</a>
						{/if}
						{#if scope === 'live' && liveBudget}
							<a href="/risk?scope=live#budget" class="text-sc-accent hover:underline">Portfolio budget and strategy caps →</a>
						{/if}
						<a href="/diagnostics" class="text-sc-ink2 hover:text-sc-ink hover:underline">System diagnostics →</a>
					</div>
				</section>
			{:else if !shared}
				<a class="text-xs text-sc-accent hover:underline" href="/risk?scope=live#limits">Review live balance baselines →</a>
			{/if}

			{#if scope === 'live'}
				<details class="drawer" id="netting" open={$page.url.hash === '#netting'}>
					<summary>
						<span>Advanced: Shared capital pool &amp; position netting</span>
						<span class="text-xs font-medium text-sc-accent">Show / hide</span>
					</summary>
					<div class="space-y-3 px-4 pb-4">
						<SharedPoolSettingsPanel />
						<LiveNettingPanel />
					</div>
				</details>
				<details class="drawer">
					<summary>
						<span>Advanced: Paper qualification &amp; live verification</span>
						<span class="text-xs font-medium text-sc-accent">Show / hide</span>
					</summary>
					<div class="px-4 pb-4">
						<PaperPolicyPanel />
					</div>
				</details>
			{:else}
				<p class="text-xs text-sc-ink3">Each paper strategy uses a separate $10,000 simulated balance. Live portfolio and order book limits apply only to live orders.</p>
			{/if}
		{/if}
	{/if}
</div>
</div>

<style lang="postcss">
	.risk-shell {
		--gap: clamp(12px, 1.35vw, 18px);
		--space: clamp(14px, 1.6vw, 22px);
		container-type: inline-size;
		display: flex;
		flex-direction: column;
		gap: var(--gap);
		max-width: 1440px;
		margin: auto;
		padding: var(--space);
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	.risk-shell > :global(*) { min-width: 0; }
	.scope button { @apply min-h-8 rounded-md px-3.5 text-xs font-medium text-sc-ink2 transition-colors hover:bg-sc-hover hover:text-sc-ink; }
	.scope button[aria-pressed='true'] { @apply bg-sc-accent/15 font-semibold text-sc-accent; }
	.scope button:first-child[aria-pressed='true'] { @apply bg-amber-500/15 text-amber-300; }

	.navigation { margin-top: calc(-0.4 * var(--gap)); }
	.navigation nav { @apply flex flex-wrap gap-4; }
	.navigation nav a {
		@apply inline-flex min-h-10 items-center gap-1.5 border-b-2 border-transparent px-1 text-[13px] font-medium text-sc-ink2 transition-colors hover:text-sc-ink;
		margin-bottom: -1px;
	}
	.navigation nav [aria-current] { @apply border-sc-accent text-sc-accent; }
	.tab-count {
		@apply rounded-full bg-sc-panel2 px-1.5 py-0.5 text-[11px] leading-none text-sc-ink3;
	}
	.navigation nav [aria-current] .tab-count { @apply bg-sc-accent/15 text-sc-accent; }

	.status {
		--tone: #34d399;
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 14px;
		padding: 14px 18px;
		background: color-mix(in srgb, var(--tone) 9%, #111824);
		border: 1px solid color-mix(in srgb, var(--tone) 30%, #111824);
		border-radius: 12px;
	}
	.status.critical { --tone: #f87171; }
	.status.caution { --tone: #fbbf24; }
	.emblem {
		color: var(--tone);
		background: color-mix(in srgb, var(--tone) 15%, transparent);
		@apply grid size-10 shrink-0 place-items-center rounded-full;
	}
	.health-pill {
		@apply inline-flex items-center rounded-full border border-sc-line bg-sc-panel px-2.5 py-0.5 text-[11px] font-medium text-sc-ink2;
	}
	.health-pill.ok { @apply border-emerald-500/35 text-emerald-300; }
	.health-pill.warn { @apply border-amber-500/35 text-amber-300; }
	.health-pill.bad { @apply border-red-500/40 text-red-300; }

	.kpi-grid {
		display: grid;
		grid-template-columns: repeat(4, minmax(0, 1fr));
		gap: 10px;
	}
	.kpi {
		@apply flex flex-col gap-0.5 rounded-xl border border-sc-line bg-sc-panel px-3.5 py-3;
	}
	.kpi:first-child { background: linear-gradient(115deg, #192c44, #101824); }
	.usage { height: 4px; background: #27364a; margin-top: 9px; border-radius: 5px; overflow: hidden; }
	.usage span { display: block; height: 100%; background: #8dbfff; }
	.usage .near { background: #f9bd61; }
	.usage .full { background: #ff7587; }
	.kpi-label { font-size: 13px; color: #b0c2d9; }
	.kpi-val { @apply text-[22px] font-semibold tracking-tight text-sc-ink; }
	.kpi-sub { font-size: 12px; color: #a4b5cc; }

	.rules-grid {
		display: grid;
		grid-template-columns: repeat(2, minmax(0, 1fr));
		gap: var(--gap);
		align-items: start;
	}
	.rules-grid.single { grid-template-columns: minmax(0, 1fr); }

	.drawer { @apply min-w-0 rounded-xl border border-sc-line bg-sc-panel; }
	.drawer > summary {
		@apply flex cursor-pointer list-none items-center justify-between gap-2 p-4 text-[13px] font-semibold text-sc-ink2 hover:text-sc-ink;
	}
	.drawer > summary::-webkit-details-marker { display: none; }

	@container (max-width: 780px) {
		.kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
		.rules-grid { grid-template-columns: minmax(0, 1fr); }
	}
	@container (max-width: 620px) {
		.context { order: 3; }
		.scope { order: 2; }
		header { justify-content: space-between; gap: 8px; }
		header::after { content: ''; flex-basis: 100%; order: 1; }
		.scope button { padding-inline: 10px; }
		.navigation nav { gap: 10px; }
		.navigation nav a { font-size: 12px; }
	}
</style>
