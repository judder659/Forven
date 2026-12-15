<script lang="ts">
	import { accountPolicy, resettableHalt } from '$lib/utils/tradingDesk/gates';
	import { liveActivity, liveNetwork } from '$lib/utils/liveDashboard';
	import { browserCredentials, forgetAccess } from '$lib/api/core';
	import { onMount } from 'svelte';
	import { fly } from 'svelte/transition';
	import { forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import {
		forvenDashboard,
		shellHealth,
		forvenOpenTrades,
		forvenRisk,
		forvenSentiment,
		forvenRegime,
	} from '$lib/stores/forven';
	import { simulationActive, simulationPhase, simulationTime } from '$lib/stores/simulation';
	import type { PausedManualCounts, SystemMode } from '$lib/api';
	import { dismissable } from '$lib/actions/dismissable';
	import { triggerHeartbeat } from '$lib/stores/heartbeat';
	import { modes, operatorReview, reviewHalt, reviewMode, reviewReset, systemModeDescription } from '$lib/stores/operatorReview';
	import OperatorReview from './OperatorReview.svelte';
	import {
		formatRegimeLabel,
		regimeBadgeClass,
		type RegimeLike,
	} from '$lib/utils/labRegime';
	import LivePnlTicker from '$lib/components/forven/LivePnlTicker.svelte';
	import UpdatePill from '$lib/components/updates/UpdatePill.svelte';
	import NotificationCenter from '$lib/components/NotificationCenter.svelte';

	interface RegimeSnapshot extends RegimeLike {
		confidence?: number | null;
		adx?: number | null;
		ema_alignment?: string | null;
		atr_ratio?: number | null;
		rsi?: number | null;
		since?: number | null;
	}

	const REGIME_ASSETS = ['BTC', 'ETH', 'SOL'] as const;

	let healthOpen = false;
	let marketOpen = false;
	let connecting = true;
	let connectedBefore = false;
	$: if ($forvenWsConnected) connectedBefore = true;
	let modeOpen = false;

	onMount(() => {
		const timer = setTimeout(() => connecting = false, 5000);
		return () => clearTimeout(timer);
	});

	function requestSystemMode(target: SystemMode): void {
		if (!systemMode || !current) return;
		healthOpen = false;
		reviewMode($forvenDashboard, target);
	}

	function emptyPausedManualCounts(): PausedManualCounts {
		return { agent_tasks: 0, brain_tasks: 0, total: 0 };
	}

	function normalizePausedManualCounts(value: unknown): PausedManualCounts {
		if (!value || typeof value !== 'object') return emptyPausedManualCounts();
		const raw = value as Record<string, unknown>;
		const agentTasks = Number(raw.agent_tasks ?? 0);
		const brainTasks = Number(raw.brain_tasks ?? 0);
		const total = Number(raw.total ?? agentTasks + brainTasks);
		return {
			agent_tasks: Number.isFinite(agentTasks) ? agentTasks : 0,
			brain_tasks: Number.isFinite(brainTasks) ? brainTasks : 0,
			total: Number.isFinite(total) ? total : 0,
		};
	}

	function pausedManualSummary(counts: PausedManualCounts): string {
		if (counts.total <= 0) {
			return 'Manual mode pauses autonomous work. Trading has separate controls.';
		}
		const pausedLabel = counts.total === 1 ? '1 queued run paused' : `${counts.total} queued runs paused`;
		return `Manual mode — background work frozen (${pausedLabel}).`;
	}

	$: current = $shellHealth === 'ready';
	$: systemMode = current ? modes.find(option => option.value === $forvenDashboard?.system_mode)?.value ?? null : null;
	$: pausedManualCounts = normalizePausedManualCounts($forvenDashboard?.paused_manual_counts);
	const signedIn = Object.values(browserCredentials()).some(Boolean);
	function signOut(): void {
		forgetAccess();
		window.location.reload();
	}

	$: activity = liveActivity($forvenDashboard, $forvenRisk, $forvenOpenTrades);
	$: liveArmed = activity.strategyCount + activity.botCount;
	$: liveDetail = liveArmed ? `${liveArmed} armed` : `${activity.positionCount} open`;
	$: hlNetwork = liveNetwork($forvenDashboard);
	$: daemonStatus = current && $forvenDashboard ? ($forvenDashboard.daemon_running ? 'ACTIVE' : 'OFFLINE') : 'SYNCING';
	$: sentimentScore = typeof ($forvenSentiment as Record<string, unknown> | null)?.composite === 'number'
		? ($forvenSentiment as Record<string, number>).composite
		: null;
	$: canReset = current && resettableHalt($forvenDashboard, $forvenRisk);
	$: gate = accountPolicy($forvenDashboard, $forvenRisk);
	$: tradingAllowed = current || gate === false ? gate : null;
	$: tradingReason = $forvenDashboard?.trading_allowed === false && $forvenDashboard.trading_reason || 'Check Risk for details';
	$: killSwitchActive = Boolean($forvenRisk?.kill_switch_active || ($forvenDashboard?.risk as Record<string, unknown> | undefined)?.kill_switch_active);
	$: wsConnected = $forvenWsConnected;
	$: simTimeFormatted = $simulationTime ? new Date($simulationTime).toLocaleString() : '--';
	$: simPhase = ($simulationPhase || 'idle').toUpperCase();

	$: streamLost = !wsConnected && (connectedBefore || !connecting);
	$: healthState = (() => {
		if (!current || daemonStatus === 'SYNCING' || (!wsConnected && !streamLost)) {
			return {
				label: $shellHealth === 'stale' ? 'Status stale' : 'Checking',
				dot: 'bg-yellow-400',
				pill: 'border-yellow-900/70 bg-yellow-500/5 text-yellow-300',
			};
		}
		if (daemonStatus === 'OFFLINE' || streamLost) {
			return {
				label: streamLost && daemonStatus === 'OFFLINE' ? 'Offline' : streamLost ? 'Reconnecting' : 'Daemon off',
				dot: 'bg-red-500',
				pill: 'border-red-900/80 bg-red-500/10 text-red-300',
			};
		}
		return {
			label: 'Online',
			dot: 'bg-emerald-400',
			pill: 'border-transparent text-sc-ink2 hover:text-sc-ink hover:bg-sc-raise',
		};
	})();

	$: regimeEntries = (() => {
		const map = ($forvenRegime as Record<string, RegimeSnapshot> | null) ?? {};
		return REGIME_ASSETS.map((asset) => ({
			asset,
			snapshot: map[asset] ?? null,
		})).filter((entry): entry is { asset: (typeof REGIME_ASSETS)[number]; snapshot: RegimeSnapshot } => entry.snapshot !== null);
	})();



	$: modeGroupTitle = systemMode === 'manual'
		? pausedManualSummary(pausedManualCounts)
		: systemMode ? systemModeDescription(systemMode) : 'Refresh status to check autonomy.';

	function regimeArrow(snapshot: RegimeSnapshot): string {
		const label = formatRegimeLabel(snapshot);
		if (label.startsWith('TREND UP')) return '▲';
		if (label.startsWith('TREND DOWN')) return '▼';
		if (label.startsWith('HIGH')) return '⚡';
		return '↔';
	}

	function sinceText(since: number | null | undefined): string {
		if (!since || !Number.isFinite(since)) return '';
		const seconds = Math.max(0, Date.now() / 1000 - since);
		const days = Math.floor(seconds / 86400);
		const hours = Math.floor((seconds % 86400) / 3600);
		if (days > 0) return `${days}d ${hours}h`;
		const minutes = Math.floor((seconds % 3600) / 60);
		if (hours > 0) return `${hours}h ${minutes}m`;
		return `${minutes}m`;
	}

	function sentimentTextClass(score: number | null): string {
		if (score === null) return 'text-sc-ink3';
		if (score >= 60) return 'text-emerald-400';
		if (score >= 40) return 'text-yellow-400';
		return 'text-red-400';
	}

	function sentimentBarClass(score: number | null): string {
		if (score === null) return 'bg-sc-ink4';
		if (score >= 60) return 'bg-emerald-400';
		if (score >= 40) return 'bg-yellow-400';
		return 'bg-red-400';
	}

	function sentimentLabel(score: number | null): string {
		if (score === null) return 'Unavailable';
		if (score >= 75) return 'Extreme Greed';
		if (score >= 60) return 'Greed';
		if (score >= 40) return 'Neutral';
		if (score >= 25) return 'Fear';
		return 'Extreme Fear';
	}

</script>

{#if $operatorReview}<OperatorReview review={$operatorReview} />{/if}

<header
	class="relative z-30 min-h-[58px] flex-wrap py-2 shrink-0 border-b border-sc-line bg-sc-bg px-3 sm:px-5 flex items-center gap-x-4 gap-y-1 select-none"
	data-testid="global-control-strip"
>
	<!-- Left Zone: System Health, Environment & Update Pill -->
	<div class="flex flex-wrap items-center gap-2">
		<slot name="navigation" />
		<!-- System Health Popover -->
		<div class="inline-flex sm:relative" use:dismissable={() => (healthOpen = false)}>
			<button
				type="button"
				data-testid="system-health-trigger"
				class={`inline-flex h-7 items-center gap-2 rounded-md border px-1 text-[13px] font-medium whitespace-nowrap transition-colors ${
					healthOpen ? 'border-sc-ink bg-sc-raise text-sc-ink' : healthState.pill
				}`}
				aria-expanded={healthOpen}
				aria-haspopup="dialog"
				title={`Daemon ${daemonStatus} · WS ${wsConnected ? 'Live' : 'Offline'}`}
				on:click={() => {
					healthOpen = !healthOpen;
					if (healthOpen) marketOpen = false;
				}}
			>
				<span class={`h-1.5 w-1.5 shrink-0 rounded-full ${healthState.dot}`}></span>
				<span>{healthState.label}</span>
				<svg
					class={`h-3 w-3 text-sc-ink3 transition-transform ${healthOpen ? 'rotate-180' : ''}`}
					viewBox="0 0 20 20"
					fill="currentColor"
					aria-hidden="true"
				>
					<path
						fill-rule="evenodd"
						d="M5.23 7.21a.75.75 0 011.06.02L10 11.168l3.71-3.938a.75.75 0 111.08 1.04l-4.25 4.5a.75.75 0 01-1.08 0l-4.25-4.5a.75.75 0 01.02-1.06z"
						clip-rule="evenodd"
					/>
				</svg>
			</button>

			{#if healthOpen}
				<div
					data-testid="system-health-popover"
					role="dialog"
					aria-label="System health and runtime status"
					transition:fly={{ y: -4, duration: 130 }}
					class="absolute left-3 sm:left-0 top-full z-50 mt-1.5 max-h-[48dvh] w-72 max-w-[90vw] overflow-y-auto rounded-md border border-sc-line2 bg-sc-panel p-3 shadow-2xl"
				>
					<div class="mb-2 flex items-center justify-between">
						<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
							System Health
						</span>
						<a
							href="/diagnostics"
							on:click={() => (healthOpen = false)}
							class="text-[11px] text-sc-ink3 hover:text-sc-ink transition-colors"
						>
							Diagnostics →
						</a>
					</div>

					<div class="divide-y divide-sc-line rounded-md border border-sc-line bg-sc-panel2/70 text-[12px]">
						<div class="flex items-center justify-between px-2.5 py-2">
							<span class="text-sc-ink2">Daemon</span>
							<span class="inline-flex items-center gap-1.5 font-plex-cond text-[11px] uppercase tracking-[0.06em]">
								<span class={`h-1.5 w-1.5 rounded-full ${daemonStatus === 'OFFLINE' ? 'bg-red-500' : daemonStatus === 'SYNCING' ? 'bg-yellow-400' : 'bg-emerald-400'}`}></span>
								<span class={daemonStatus === 'OFFLINE' ? 'text-red-400' : daemonStatus === 'SYNCING' ? 'text-yellow-400' : 'text-emerald-400'}>
									{daemonStatus}
								</span>
							</span>
						</div>
						<div class="flex items-center justify-between px-2.5 py-2">
							<span class="text-sc-ink2">Websocket</span>
							<span class="inline-flex items-center gap-1.5 font-plex-cond text-[11px] uppercase tracking-[0.06em]">
								<span class={`h-1.5 w-1.5 rounded-full ${wsConnected ? 'bg-emerald-400' : 'bg-red-500'}`}></span>
								<span class={wsConnected ? 'text-emerald-400' : 'text-red-400'}>
									{wsConnected ? 'Connected' : 'Reconnecting'}
								</span>
							</span>
						</div>
						<div class="flex items-center justify-between px-2.5 py-2">
							<span class="text-sc-ink2">Execution</span>
							<span class="font-plex-cond text-[11px] uppercase tracking-[0.06em] text-sc-ink">
								{activity.live ? liveDetail : current && activity.liveIdle ? 'Live mode' : current && activity.paperOnly ? 'Paper' : 'Unknown'}
								{#if hlNetwork}
									<span class={`ml-1 ${hlNetwork === 'mainnet' ? 'text-red-400' : 'text-emerald-400'}`}>
										· {hlNetwork.toUpperCase()}
									</span>
								{/if}
							</span>
						</div>
						<div class="flex items-center justify-between px-2.5 py-2">
							<span class="text-sc-ink2">Trading Gate</span>
							<a
								href="/risk"
								on:click={() => (healthOpen = false)}
								class={`font-plex-cond text-[11px] uppercase tracking-[0.06em] hover:underline ${
									tradingAllowed == null ? 'text-sc-ink3' : tradingAllowed ? 'text-emerald-400' : 'text-red-400'
								}`}
							>
								{tradingAllowed == null ? 'Unknown' : tradingAllowed ? ($forvenDashboard?.account?.source === 'paper' ? 'Simulated account' : 'Allowed by policy') : 'Halted'}
							</a>
						</div>
						{#if signedIn}
							<button class="w-full px-2.5 py-2 text-left hover:underline" on:click={signOut}>Sign out of this dashboard</button>
						{/if}
					</div>

					<div class="mt-2.5 rounded-md border border-sc-line bg-sc-bg/60 px-2.5 py-2">
						<div class="flex items-center justify-between gap-2">
							<span class="font-plex-cond text-[10px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
								Autonomy · {modes.find((m) => m.value === systemMode)?.label ?? 'Unknown'}
							</span>
							{#if systemMode === 'manual'}
								<button
									type="button"
									class="rounded px-1.5 py-0.5 text-[10px] font-medium text-yellow-300 border border-yellow-900/70 bg-yellow-500/10 hover:bg-yellow-500/20 transition-colors"
									on:click={() => requestSystemMode('semi_auto')}
								>
									Switch to Semi
								</button>
							{:else if systemMode === 'semi_auto'}
								<button
									type="button"
									class="rounded px-1.5 py-0.5 text-[10px] font-medium text-sc-ink2 border border-sc-line2 hover:bg-sc-raise hover:text-sc-ink transition-colors"
									on:click={() => requestSystemMode('auto')}
								>
									Switch to Auto
								</button>
							{/if}
						</div>
						<p class="mt-1 text-[11px] leading-snug text-sc-ink3">
							{#if systemMode === 'manual'}
								{pausedManualSummary(pausedManualCounts)}
							{:else if systemMode === 'semi_auto'}
								Idea generation is off. Submitted ideas still run through the pipeline.
							{:else if systemMode === 'auto'}
								Full autonomous pipeline active within daily budget.
							{:else}
								Refresh the dashboard to check autonomy.
							{/if}
						</p>
					</div>
				</div>
			{/if}
		</div>

		<!-- Environment / Exposure Pill -->
		{#if activity.live}
			<a
				href="/live-trades"
				class="inline-flex h-7 items-center gap-1.5 rounded-md border px-2.5 text-xs font-semibold capitalize whitespace-nowrap hover:underline {hlNetwork === 'testnet' ? 'border-emerald-900/80 bg-emerald-500/10 text-emerald-400' : 'border-red-900/90 bg-red-500/10 text-red-400'}"
				title={`${liveArmed} armed · ${activity.positionCount} open positions · ${hlNetwork ?? 'network unknown'}`}
			>
				<span class="h-1.5 w-1.5 rounded-full bg-current"></span>
				{hlNetwork ?? 'Network unknown'} · {liveDetail}{current ? '' : ' · last known'}
			</a>
		{:else if current && activity.liveIdle}
			<a href="/live-trades" class="inline-flex h-7 items-center rounded-md border px-2 text-xs font-semibold capitalize hover:underline {hlNetwork === 'testnet' ? 'border-emerald-800 text-emerald-400' : 'border-red-800 text-red-300'}"
				title="Live execution is configured. No open positions or armed strategies or bots reported.">
				Live mode · {hlNetwork ?? 'network unknown'}
			</a>
		{:else if current && activity.paperOnly}
			<span class="inline-flex h-7 items-center rounded-md border border-sc-line2 bg-sc-panel2 px-2 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] whitespace-nowrap text-sc-ink2"
				title="No armed strategies, armed bots or open live positions reported">
				Paper{hlNetwork ? ` · ${hlNetwork} configured` : ' · simulated'}
			</span>
		{:else if hlNetwork}
			<span
				class={`inline-flex h-7 items-center rounded-md border px-2 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] whitespace-nowrap ${
					hlNetwork === 'mainnet'
						? 'border-red-900/80 bg-red-500/10 text-red-400'
						: 'border-emerald-900/70 bg-emerald-500/5 text-emerald-400/90'
				}`}
				title={hlNetwork === 'mainnet'
					? `HyperLiquid MAINNET — orders use real funds`
					: `HyperLiquid testnet — no real funds at risk`}
			>
				{hlNetwork === 'mainnet' ? 'MAINNET' : 'TESTNET'} · checking
			</span>
		{:else}
			<span
				class={`inline-flex h-7 items-center rounded-md border px-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] whitespace-nowrap ${
					$forvenDashboard?.execution_mode === 'live'
						? 'border-red-900/80 bg-red-500/10 text-red-400'
						: 'border-sc-line2 bg-sc-panel2/40 text-sc-ink3'
				}`}
				title="Waiting for verified exchange status"
			>
				Network unknown
			</span>
		{/if}

		<!-- Surfaced only when trading is halted or kill switch is active -->
		{#if killSwitchActive || tradingAllowed === false}
			<a
				href="/risk"
				class="inline-flex h-7 items-center gap-1.5 rounded-md border border-red-900 bg-red-500/15 px-2.5 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] text-red-300 whitespace-nowrap hover:bg-red-500/25 transition-colors"
				title={tradingReason}
			>
				<span class="h-1.5 w-1.5 rounded-full bg-red-400"></span>
				{killSwitchActive ? 'Kill Switch' : 'Halted'}
			</a>
		{/if}

		<UpdatePill />
	</div>

	<slot name="notices" />
	<div class="flex items-center sm:ml-auto">

		<div class="inline-flex sm:relative" use:dismissable={() => (marketOpen = false)}>
			<button
				type="button"
				data-testid="market-telemetry-trigger"
				class={`inline-flex h-7 items-center gap-1 rounded-md border px-1 whitespace-nowrap transition-colors ${
					marketOpen
						? 'border-sc-ink bg-sc-raise text-sc-ink'
						: 'border-sc-line2 bg-sc-panel2/60 text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink'
				}`}
				aria-expanded={marketOpen}
				aria-haspopup="dialog"
				title="Market regimes (BTC/ETH/SOL) and Fear & Greed index"
				on:click={() => {
					marketOpen = !marketOpen;
					if (marketOpen) healthOpen = false;
				}}
			>
				<span class="text-[13px]">Markets</span>
				<svg
					class={`h-3 w-3 text-sc-ink3 transition-transform ${marketOpen ? 'rotate-180' : ''}`}
					viewBox="0 0 20 20"
					fill="currentColor"
					aria-hidden="true"
				>
					<path
						fill-rule="evenodd"
						d="M5.23 7.21a.75.75 0 011.06.02L10 11.168l3.71-3.938a.75.75 0 111.08 1.04l-4.25 4.5a.75.75 0 01-1.08 0l-4.25-4.5a.75.75 0 01.02-1.06z"
						clip-rule="evenodd"
					/>
				</svg>
			</button>

			{#if marketOpen}
				<div
					data-testid="market-telemetry-popover"
					role="dialog"
					aria-label="Market telemetry"
					transition:fly={{ y: -4, duration: 130 }}
					class="absolute right-3 top-full z-50 mt-1.5 max-h-[48dvh] w-80 max-w-[90vw] overflow-y-auto sm:right-0 rounded-md border border-sc-line2 bg-sc-panel p-3 shadow-2xl"
				>
					<div class="mb-3 text-sm text-sc-ink2">Unrealized P&amp;L</div>
					<div class="mb-3"><LivePnlTicker /></div>
					<!-- Fear & Greed Block -->
					<div class="rounded-md border border-sc-line bg-sc-panel2/70 p-2.5">
						<div class="flex items-baseline justify-between gap-2">
							<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
								Fear &amp; Greed Index
							</span>
							<div class="flex items-baseline gap-1.5">
								<span class={`font-mono text-sm font-semibold tabular-nums ${sentimentTextClass(sentimentScore)}`}>
									{sentimentScore !== null ? Math.round(sentimentScore) : '--'}
								</span>
								<span class="text-[11px] text-sc-ink3">{sentimentLabel(sentimentScore)}</span>
							</div>
						</div>
						<div class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-sc-raise">
							<div
								class={`h-full rounded-full transition-all ${sentimentBarClass(sentimentScore)}`}
								style={`width: ${sentimentScore !== null ? Math.max(0, Math.min(100, Math.round(sentimentScore))) : 0}%`}
							></div>
						</div>
					</div>

					<!-- Regimes Block -->
					<div class="mt-3">
						<div class="mb-1.5 flex items-center justify-between">
							<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
								Market Regimes
							</span>
							<span class="text-[10px] text-sc-ink4">Causal classifier</span>
						</div>

						{#if regimeEntries.length === 0}
							<div class="rounded-md border border-sc-line bg-sc-panel2/40 px-2.5 py-3 text-center text-[11px] text-sc-ink3">
								Waiting for regime telemetry…
							</div>
						{:else}
							<div class="space-y-1.5">
								{#each regimeEntries as { asset, snapshot } (asset)}
									<div class="rounded-md border border-sc-line bg-sc-panel2/60 p-2">
										<div class="flex items-center justify-between gap-2">
											<div class="flex items-center gap-2">
												<span class="font-mono text-[11px] font-semibold text-sc-ink">{asset}</span>
												<span
													class={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-plex-cond text-[10px] font-medium uppercase tracking-[0.06em] ${regimeBadgeClass(snapshot)}`}
												>
													{regimeArrow(snapshot)} {formatRegimeLabel(snapshot)}
												</span>
											</div>
											<div class="flex items-center gap-2 font-mono text-[10px] tabular-nums text-sc-ink3">
												{#if typeof snapshot.confidence === 'number'}
													<span>{Math.round(snapshot.confidence * 100)}%</span>
												{/if}
												{#if snapshot.since}
													<span>{sinceText(snapshot.since)}</span>
												{/if}
											</div>
										</div>
										<div class="mt-1.5 grid grid-cols-4 gap-1 border-t border-sc-line/70 pt-1.5 text-[10px]">
											<div>
												<span class="block text-sc-ink4">ADX</span>
												<span class="font-mono tabular-nums text-sc-ink2">{snapshot.adx ?? '—'}</span>
											</div>
											<div>
												<span class="block text-sc-ink4">EMA</span>
												<span class="font-mono text-sc-ink2">{snapshot.ema_alignment ?? '—'}</span>
											</div>
											<div>
												<span class="block text-sc-ink4">ATR</span>
												<span class="font-mono tabular-nums text-sc-ink2">{snapshot.atr_ratio ?? '—'}</span>
											</div>
											<div>
												<span class="block text-sc-ink4">RSI</span>
												<span class="font-mono tabular-nums text-sc-ink2">{snapshot.rsi ?? '—'}</span>
											</div>
										</div>
									</div>
								{/each}
							</div>
						{/if}
					</div>
				</div>
			{/if}
		</div>
	</div>

	<!-- Right Zone: System Mode, Emergency Halt & Notifications -->
	<div class="flex flex-wrap items-center justify-end gap-1.5 max-sm:ml-auto">
		<div class="inline-flex sm:relative" use:dismissable={() => (modeOpen = false)}>
			<button type="button" class="inline-flex h-8 items-center gap-1.5 px-1 text-[13px] font-medium text-sc-ink2 hover:text-sc-ink"
				aria-label="Automation mode" aria-expanded={modeOpen} title={systemMode ? modeGroupTitle : 'Automation mode unavailable'}
				on:click={() => (modeOpen = !modeOpen)}>
				{systemMode ? modes.find(m => m.value === systemMode)?.short : 'Mode unknown'}
				{#if systemMode && systemMode === 'manual' && pausedManualCounts.total > 0}({pausedManualCounts.total}){/if}
				<svg class="h-3 w-3" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m3 6 5 5 5-5"/></svg>
			</button>
			{#if modeOpen}
				<div class="absolute right-3 sm:right-0 top-full z-50 mt-2 w-72 max-w-[90vw] rounded-lg border border-sc-line2 bg-sc-panel p-4 shadow-xl">
					<p class="mb-3 text-sm font-medium">Automation mode</p>
					<div
						class="inline-flex h-7 items-center rounded-md border border-sc-line2 bg-sc-bg/70 p-0.5 gap-0.5"
						role="group"
						aria-label="System mode"
						title={modeGroupTitle}
					>
						{#each modes as option (option.value)}
							<button
								type="button"
								class={`inline-flex h-full items-center gap-1 rounded-[4px] px-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] whitespace-nowrap transition-colors ${
									systemMode === option.value
										? option.value === 'auto'
											? 'bg-red-500/15 text-red-300'
											: option.value === 'semi_auto'
												? 'bg-sc-raise text-sc-ink'
												: 'bg-yellow-500/15 text-yellow-300'
										: 'text-sc-ink3 hover:text-sc-ink'
								}`}
								disabled={!systemMode}
								on:click={() => { modeOpen = false; requestSystemMode(option.value); }}
								title={systemModeDescription(option.value)} aria-label={option.value === 'semi_auto' ? 'Semi-automatic' : option.label} aria-pressed={systemMode === option.value}
							>
								<span>{option.short}</span>
								{#if option.value === 'manual' && systemMode === 'manual' && pausedManualCounts.total > 0}
									<span
										class="inline-flex h-3.5 min-w-[14px] items-center justify-center rounded bg-yellow-500/20 px-1 font-mono text-[9px] tabular-nums text-yellow-300"
										title={pausedManualSummary(pausedManualCounts)}
									>
										{pausedManualCounts.total}
									</span>
								{/if}
							</button>
						{/each}
					</div>
					<p class="mt-3 text-xs leading-relaxed text-sc-ink2">{systemMode ? modeGroupTitle : 'Waiting for system status.'}</p>
				</div>
			{/if}
		</div>

		<span class="h-4 w-px bg-sc-line" aria-hidden="true"></span>

		{#if canReset}
			<button
				type="button"
				class="inline-flex h-7 items-center rounded-md border border-sc-line2 bg-sc-panel2/60 px-2.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink whitespace-nowrap transition-colors"
				on:click={() => reviewReset($forvenDashboard, $forvenRisk)}
			>
				Reset Halt
			</button>
		{/if}

		<button
			type="button"
			data-testid="emergency-halt-btn"
			class="inline-flex h-7 items-center gap-1.5 rounded-md border border-red-900/80 bg-red-500/5 px-2.5 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] text-red-400 hover:bg-red-500 hover:border-red-500 hover:text-sc-ink whitespace-nowrap transition-colors"
			title="Pause new entries and request exits for all live positions"
			on:click={() => reviewHalt($forvenDashboard)}
		>
			<svg class="h-3.5 w-3.5 shrink-0" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
				<path
					fill-rule="evenodd"
					d="M6.464 2.464A1.5 1.5 0 017.525 2h4.95a1.5 1.5 0 011.06.44l3.525 3.525a1.5 1.5 0 01.44 1.06v4.95a1.5 1.5 0 01-.44 1.06l-3.525 3.525a1.5 1.5 0 01-1.06.44h-4.95a1.5 1.5 0 01-1.06-.44L2.94 13.035a1.5 1.5 0 01-.44-1.06v-4.95a1.5 1.5 0 01.44-1.06l3.524-3.5ZM7.75 7.75a.75.75 0 00-.75.75v3c0 .414.336.75.75.75h4.5a.75.75 0 00.75-.75v-3a.75.75 0 00-.75-.75h-4.5Z"
					clip-rule="evenodd"
				/>
			</svg>
			<span><span class="hidden xl:inline">Emergency</span> Halt</span>
		</button>

		<NotificationCenter />
		<slot />
	</div>
</header>

<!-- Critical Alert Strips Only (WS Offline, Trading Halted, Simulation Active) -->
{#if $shellHealth === 'stale'}
	<div data-testid="shell-stale" role="alert" class="flex items-center justify-between gap-3 border-b border-amber-800/50 bg-amber-500/10 px-4 py-2 text-xs text-amber-300">
		<span>Could not refresh all dashboard readings. Some values may be out of date.</span>
		<button type="button" class="shrink-0 underline" on:click={triggerHeartbeat}>Retry</button>
	</div>
{/if}
{#if streamLost}
	<div
		data-testid="ws-offline-banner"
		class="border-b border-red-900/80 bg-red-500/10 px-4 py-1.5 flex items-center gap-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-red-300"
	>
		<span class="h-1.5 w-1.5 shrink-0 rounded-full bg-red-400"></span>
		<span>Live updates paused. Reconnecting…</span>
	</div>
{/if}

{#if tradingAllowed === false}
	<div
		data-testid="trading-halted-banner"
		class="border-b border-red-900/80 bg-red-500/10 px-4 py-1.5 flex items-center justify-between gap-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-red-300"
	>
		<span class="flex items-center gap-2 min-w-0 truncate">
			<span class="h-1.5 w-1.5 shrink-0 rounded-full bg-red-400"></span>
			<span class="truncate">Trading halted: {tradingReason}</span>
		</span>
		{#if canReset}
			<button
				type="button"
				class="shrink-0 rounded-md border border-red-900/80 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-[0.06em] text-red-200 hover:bg-red-500/20 transition-colors"
				on:click={() => reviewReset($forvenDashboard, $forvenRisk)}
			>
				Reset Halt
			</button>
		{:else}
			<a href="/risk" class="shrink-0 underline">Review Risk</a>
		{/if}
	</div>
{/if}

{#if $simulationActive}
	<div
		data-testid="simulation-active-banner"
		class="border-b border-sc-line2 bg-sc-ink/5 px-4 py-1.5 flex items-center justify-between gap-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink"
	>
		<span class="flex items-center gap-2">
			<span class="h-1.5 w-1.5 shrink-0 rounded-full bg-sc-ink"></span>
			Simulation Active &mdash; Virtual Time: {simTimeFormatted} &mdash; {simPhase}
		</span>
		<a
			href="/lab"
			class="rounded-md border border-sc-line2 px-2 py-0.5 text-[10px] hover:bg-sc-ink hover:text-black transition-colors"
		>
			Open Strategies
		</a>
	</div>
{/if}
