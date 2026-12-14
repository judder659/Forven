<script lang="ts">
	import { accountPolicy, resettableHalt } from '$lib/utils/tradingDesk/gates';
	import { liveNetwork } from '$lib/utils/liveDashboard';
	import { onDestroy, onMount, tick } from 'svelte';
	import { fly } from 'svelte/transition';
	import { forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import {
		forvenDashboard,
		forvenRisk,
		forvenSentiment,
		forvenRegime,
	} from '$lib/stores/forven';
	import { simulationActive, simulationPhase, simulationTime } from '$lib/stores/simulation';
	import {
		getSystemStatus,
		setSystemMode,
		resetTradingHalt,
		setForvenExecutionMode,
		triggerForvenEmergencyHalt,
		type PausedManualCounts,
		type SystemMode,
	} from '$lib/api';
	import { dismissable } from '$lib/actions/dismissable';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import {
		formatRegimeLabel,
		regimeBadgeClass,
		regimeSwatchClass,
		type RegimeLike,
	} from '$lib/utils/labRegime';
	import LivePnlTicker from '$lib/components/forven/LivePnlTicker.svelte';
	import UpdatePill from '$lib/components/updates/UpdatePill.svelte';
	import NotificationCenter from '$lib/components/NotificationCenter.svelte';

	type ModalAction = 'mode-toggle' | 'emergency-halt' | 'trading-reset' | 'system-mode-change' | null;
	type ExecutionMode = 'paper' | 'live';

	interface RegimeSnapshot extends RegimeLike {
		confidence?: number | null;
		adx?: number | null;
		ema_alignment?: string | null;
		atr_ratio?: number | null;
		rsi?: number | null;
		since?: number | null;
	}

	const REGIME_ASSETS = ['BTC', 'ETH', 'SOL'] as const;

	let systemPaused = false;
	let generationPaused = false;
	let systemMode: SystemMode = 'manual';
	let systemModeTarget: SystemMode = 'manual';
	let wsConnected = false;
	let realtime: RealtimeRefreshController | null = null;
	let actionError = '';
	let actionBusy = false;
	let modalOpen = false;
	let modalAction: ModalAction = null;
	// FE-05: focus target when the confirm dialog opens.
	let cancelButton: HTMLButtonElement | null = null;
	let executionMode: ExecutionMode = 'paper';
	let modeSwitchTarget: ExecutionMode = 'live';
	let pausedManualCounts: PausedManualCounts = emptyPausedManualCounts();

	let healthOpen = false;
	let marketOpen = false;

	const SYSTEM_MODES: { value: SystemMode; label: string; short: string }[] = [
		{ value: 'manual', label: 'Manual', short: 'MANUAL' },
		{ value: 'semi_auto', label: 'Semi', short: 'Semi-auto' },
		{ value: 'auto', label: 'Auto', short: 'AUTO' },
	];

	function normalizeSystemMode(mode: unknown): SystemMode {
		if (mode === 'auto' || mode === 'semi_auto' || mode === 'manual') return mode;
		return 'manual';
	}

	function systemModeDescription(mode: SystemMode): string {
		if (mode === 'manual') {
			return 'Manual mode: all autonomous background work freezes. Scheduled jobs stop, queued autonomous runs pause, and only direct operator actions can run until you leave manual mode.';
		}
		if (mode === 'semi_auto') {
			return 'Semi-automatic mode: agents will not write new ideas on their own. Ideas you submit are built into strategies and fully evaluated by the Gauntlet and lifecycle machinery. Trading stays active.';
		}
		return 'Fully automatic mode: agents write new ideas and build strategies from them within the daily budget, and the pipeline evaluates and promotes them. Check the exchange network and account status before trading.';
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
			return 'Manual mode — background work frozen. Only direct operator actions run.';
		}
		const pausedLabel = counts.total === 1 ? '1 queued run paused' : `${counts.total} queued runs paused`;
		return `Manual mode — background work frozen (${pausedLabel}).`;
	}

	function normalizeMode(mode: unknown): ExecutionMode {
		return mode === 'live' ? 'live' : 'paper';
	}

	$: executionMode = normalizeMode($forvenDashboard?.execution_mode);
	// execution_mode is only a global label: strategies at the live stage and
	// live-armed bots are what send real orders, so count those instead.
	$: liveArmed = ($forvenDashboard?.live_strategy_count ?? 0) + ($forvenDashboard?.live_bot_count ?? 0);
	$: hlNetwork = liveNetwork($forvenDashboard);
	$: daemonStatus = $forvenDashboard ? ($forvenDashboard.daemon_running ? 'ACTIVE' : 'OFFLINE') : 'SYNCING';
	$: sentimentScore = typeof ($forvenSentiment as Record<string, unknown> | null)?.composite === 'number'
		? ($forvenSentiment as Record<string, number>).composite
		: null;
	$: canReset = resettableHalt($forvenDashboard, $forvenRisk);
	$: tradingAllowed = accountPolicy($forvenDashboard, $forvenRisk);
	$: tradingReason = $forvenDashboard?.trading_allowed === false && $forvenDashboard.trading_reason || 'Check Risk for details';
	$: killSwitchActive = Boolean($forvenRisk?.kill_switch_active || ($forvenDashboard?.risk as Record<string, unknown> | undefined)?.kill_switch_active);
	$: modeSwitchTarget = executionMode === 'paper' ? 'live' : 'paper';
	$: wsConnected = $forvenWsConnected;
	$: simTimeFormatted = $simulationTime ? new Date($simulationTime).toLocaleString() : '--';
	$: simPhase = ($simulationPhase || 'idle').toUpperCase();

	$: healthState = (() => {
		if (daemonStatus === 'OFFLINE' || !wsConnected) {
			return {
				label: !wsConnected && daemonStatus === 'OFFLINE' ? 'Offline' : !wsConnected ? 'WS Offline' : 'Daemon Off',
				dot: 'bg-red-500',
				pill: 'border-red-900/80 bg-red-500/10 text-red-300',
			};
		}
		if (daemonStatus === 'SYNCING') {
			return {
				label: 'Syncing',
				dot: 'bg-yellow-400 animate-pulse',
				pill: 'border-yellow-900/70 bg-yellow-500/5 text-yellow-300',
			};
		}
		return {
			label: 'Online',
			dot: 'bg-emerald-400',
			pill: 'border-sc-line2 bg-sc-panel2/60 text-sc-ink2 hover:text-sc-ink hover:bg-sc-raise',
		};
	})();

	$: regimeEntries = (() => {
		const map = ($forvenRegime as Record<string, RegimeSnapshot> | null) ?? {};
		return REGIME_ASSETS.map((asset) => ({
			asset,
			snapshot: map[asset] ?? null,
		})).filter((entry): entry is { asset: (typeof REGIME_ASSETS)[number]; snapshot: RegimeSnapshot } => entry.snapshot !== null);
	})();

	$: primaryRegime = regimeEntries[0] ?? null;

	$: modeGroupTitle = systemMode === 'manual'
		? pausedManualSummary(pausedManualCounts)
		: systemModeDescription(systemMode);

	$: modalTitle = getModalTitle(modalAction, modeSwitchTarget);
	$: modalMessage = getModalMessage(modalAction, executionMode, modeSwitchTarget);
	$: modalDanger =
		modalAction === 'emergency-halt'
		|| modalAction === 'trading-reset'
		|| (modalAction === 'mode-toggle' && modeSwitchTarget === 'live')
		|| (modalAction === 'system-mode-change' && systemModeTarget === 'auto');

	function getModalTitle(action: ModalAction, targetMode: 'paper' | 'live'): string {
		if (action === 'system-mode-change') {
			const target = SYSTEM_MODES.find((m) => m.value === systemModeTarget);
			return `Switch to ${target?.label ?? systemModeTarget} mode`;
		}
		if (action === 'emergency-halt') return 'Emergency Halt';
		if (action === 'trading-reset') return 'Reset Trading Halt';
		if (action === 'mode-toggle') return `Switch To ${targetMode.toUpperCase()}`;
		return '';
	}

	function getModalMessage(action: ModalAction, currentMode: 'paper' | 'live', targetMode: 'paper' | 'live'): string {
		if (action === 'system-mode-change') {
			return systemModeDescription(systemModeTarget);
		}
		if (action === 'emergency-halt') {
			return 'This will immediately close all open positions via market orders.';
		}
		if (action === 'trading-reset') {
			return 'This clears the current trading halt, resets risk halt flags, and resumes the runtime gate. Only continue if the trigger cause is resolved.';
		}
		if (action === 'mode-toggle') {
			if (targetMode === 'live') {
				return `Switch from ${currentMode.toUpperCase()} to LIVE mode? ${hlNetwork === 'testnet' ? 'Testnet orders are simulated.' : hlNetwork === 'mainnet' ? 'Mainnet orders use real funds.' : 'Verify the network before sending orders.'}`;
			}
			return `Switch from ${currentMode.toUpperCase()} to PAPER mode?`;
		}
		return '';
	}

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

	async function loadSystemStatus() {
		try {
			const result = await getSystemStatus();
			systemPaused = result.paused;
			generationPaused = result.generation_paused ?? false;
			systemMode = normalizeSystemMode(result.system_mode);
			pausedManualCounts = normalizePausedManualCounts(result.paused_manual_counts);
		} catch {
			// System status unavailable - keep last known state
		}
	}

	function openModal(action: ModalAction) {
		healthOpen = false;
		marketOpen = false;
		actionError = '';
		modalAction = action;
		modalOpen = true;
		// FE-05: land focus on Cancel, not on whatever the page had focused —
		// otherwise a stray Enter after opening the Emergency Halt confirm
		// re-triggers the button behind the dialog.
		void tick().then(() => cancelButton?.focus());
	}

	// FE-05: Escape must cancel. The dialog previously had no keyboard exit at
	// all, and its scrim did not even take clicks.
	function handleModalKeydown(event: KeyboardEvent) {
		if (!modalOpen) return;
		if (event.key === 'Escape') {
			event.preventDefault();
			closeModal();
		}
	}

	function requestSystemMode(target: SystemMode) {
		if (target === systemMode) return;
		systemModeTarget = target;
		openModal('system-mode-change');
	}

	function closeModal(force = false) {
		modalOpen = false;
		modalAction = null;
		if (force || !actionBusy) {
			actionError = '';
		}
	}

	async function confirmModal() {
		if (!modalAction || actionBusy) return;
		if (modalAction === 'trading-reset' && !canReset) {
			actionError = 'The halt status changed. Check Risk before trying again.';
			return;
		}
		actionBusy = true;
		actionError = '';
		try {
			if (modalAction === 'system-mode-change') {
				const result = await setSystemMode(systemModeTarget);
				systemMode = normalizeSystemMode(result.system_mode);
				pausedManualCounts = normalizePausedManualCounts(result.paused_manual_counts);
				closeModal(true);
				void loadSystemStatus();
				return;
			} else if (modalAction === 'mode-toggle') {
				await setForvenExecutionMode(modeSwitchTarget);
			} else if (modalAction === 'emergency-halt') {
				await triggerForvenEmergencyHalt();
			} else if (modalAction === 'trading-reset') {
				await resetTradingHalt();
			}
			await loadSystemStatus();
			closeModal(true);
		} catch (err) {
			actionError = err instanceof Error ? err.message : 'Action failed';
		} finally {
			actionBusy = false;
		}
	}

	onMount(() => {
		void loadSystemStatus();
		realtime = createRealtimeRefresh(loadSystemStatus, {
			seeded: true,
			fallbackMs: 30_000,
			wsDebounceMs: 1200,
			wsEvents: ['kill_switch_activated', 'kill_switch_cleared', 'strategy_transition', 'trade'],
		});
		realtime.start();
	});

	onDestroy(() => {
		realtime?.stop();
		realtime = null;
	});
</script>

<!-- FE-05: Escape cancels the confirm dialog. Must live at the top level —
     `<svelte:window>` cannot be nested inside a block. -->
<svelte:window on:keydown={handleModalKeydown} />

<header
	class="relative z-30 min-h-[52px] flex-wrap py-2 shrink-0 border-b border-sc-line bg-sc-panel px-4 flex items-center justify-between gap-3 select-none"
	data-testid="global-control-strip"
>
	<!-- Left Zone: System Health, Environment & Update Pill -->
	<div class="flex flex-wrap items-center gap-2">
		<!-- System Health Popover -->
		<div class="relative inline-flex" use:dismissable={() => (healthOpen = false)}>
			<button
				type="button"
				data-testid="system-health-trigger"
				class={`inline-flex h-7 items-center gap-2 rounded-md border px-2.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] whitespace-nowrap transition-colors ${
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
					class="absolute left-0 top-full z-50 mt-1.5 w-72 rounded-md border border-sc-line2 bg-sc-panel p-3 shadow-2xl"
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
								{liveArmed > 0 ? `${hlNetwork ?? 'Unknown network'} ×${liveArmed}` : $forvenDashboard?.live_strategy_count == null || $forvenDashboard?.live_bot_count == null ? 'Unknown' : executionMode.toUpperCase()}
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
					</div>

					<div class="mt-2.5 rounded-md border border-sc-line bg-sc-bg/60 px-2.5 py-2">
						<div class="flex items-center justify-between gap-2">
							<span class="font-plex-cond text-[10px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
								Autonomy · {SYSTEM_MODES.find((m) => m.value === systemMode)?.label ?? systemMode}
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
								Autonomous idea generation is off; submitted ideas run through the pipeline.
							{:else}
								Full autonomous pipeline active within daily budget.
							{/if}
						</p>
					</div>
				</div>
			{/if}
		</div>

		<!-- Environment / Exposure Pill -->
		{#if liveArmed > 0}
			<a
				href="/live-trades"
				class="inline-flex h-7 items-center gap-1.5 rounded-md border border-red-900/90 bg-red-500/10 px-2.5 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] text-red-400 whitespace-nowrap hover:bg-red-500/20 transition-colors"
				title={`${liveArmed} deployed on ${hlNetwork ?? "an unverified network"}`}
			>
				<span class="h-1.5 w-1.5 rounded-full bg-red-400 animate-pulse"></span>
				{hlNetwork ?? 'Network unknown'} ×{liveArmed}
			</a>
		{:else if hlNetwork}
			<span
				class={`inline-flex h-7 items-center rounded-md border px-2 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] whitespace-nowrap ${
					hlNetwork === 'mainnet'
						? 'border-red-900/80 bg-red-500/10 text-red-400'
						: 'border-emerald-900/70 bg-emerald-500/5 text-emerald-400/90'
				}`}
				title={hlNetwork === 'mainnet'
					? `HyperLiquid MAINNET (${executionMode.toUpperCase()}) — orders use real funds`
					: `HyperLiquid testnet (${executionMode.toUpperCase()}) — no real funds at risk`}
			>
				{hlNetwork === 'mainnet' ? 'MAINNET' : 'TESTNET · simulated'}
			</span>
		{:else}
			<span
				class={`inline-flex h-7 items-center rounded-md border px-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] whitespace-nowrap ${
					executionMode === 'live'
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

	<!-- Center Zone: Live P&L & Market Telemetry Popover -->
	<div class="flex flex-wrap items-center gap-2">
		<LivePnlTicker />

		<div class="relative inline-flex" use:dismissable={() => (marketOpen = false)}>
			<button
				type="button"
				data-testid="market-telemetry-trigger"
				class={`inline-flex h-7 items-center gap-2 rounded-md border px-2.5 whitespace-nowrap transition-colors ${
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
				{#if regimeEntries.length > 0 && primaryRegime}
					<span class="inline-flex items-center gap-1.5">
						<span class="inline-flex items-center gap-1" aria-hidden="true">
							{#each regimeEntries as entry (entry.asset)}
								<span
									class={`h-1.5 w-1.5 rounded-full ${regimeSwatchClass(entry.snapshot)}`}
									title={`${entry.asset}: ${formatRegimeLabel(entry.snapshot)}`}
								></span>
							{/each}
						</span>
						<span class="hidden sm:inline font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink">
							{primaryRegime.asset} {regimeArrow(primaryRegime.snapshot)} {formatRegimeLabel(primaryRegime.snapshot)}
						</span>
					</span>
					<span class="h-3.5 w-px bg-sc-line2" aria-hidden="true"></span>
				{/if}

				<span class="inline-flex items-center gap-1">
					<span class="font-plex-cond text-[10px] font-semibold uppercase tracking-[0.08em] text-sc-ink3" title="Fear and Greed Index">Fear &amp; Greed</span>
					<span class={`font-mono text-[11px] font-medium tabular-nums ${sentimentTextClass(sentimentScore)}`}>
						{sentimentScore !== null ? Math.round(sentimentScore) : '--'}
					</span>
				</span>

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
					class="absolute left-1/2 top-full z-50 mt-1.5 w-80 -translate-x-1/2 rounded-md border border-sc-line2 bg-sc-panel p-3 shadow-2xl"
				>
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
	<div class="flex flex-wrap items-center justify-end gap-2">
		<div
			class="inline-flex h-7 items-center rounded-md border border-sc-line2 bg-sc-bg/70 p-0.5 gap-0.5"
			role="group"
			aria-label="System mode"
			title={modeGroupTitle}
		>
			{#each SYSTEM_MODES as option (option.value)}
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
					on:click={() => requestSystemMode(option.value)}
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

		<span class="h-4 w-px bg-sc-line" aria-hidden="true"></span>

		{#if canReset}
			<button
				type="button"
				class="inline-flex h-7 items-center rounded-md border border-sc-line2 bg-sc-panel2/60 px-2.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink whitespace-nowrap transition-colors"
				on:click={() => openModal('trading-reset')}
			>
				Reset Halt
			</button>
		{/if}

		<button
			type="button"
			data-testid="emergency-halt-btn"
			class="inline-flex h-7 items-center gap-1.5 rounded-md border border-red-900/80 bg-red-500/5 px-2.5 font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] text-red-400 hover:bg-red-500 hover:border-red-500 hover:text-sc-ink whitespace-nowrap transition-colors"
			title="Emergency Halt — immediately close all open positions via market orders"
			on:click={() => openModal('emergency-halt')}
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
	</div>
</header>

<!-- Critical Alert Strips Only (WS Offline, Trading Halted, Simulation Active) -->
{#if !wsConnected}
	<div
		data-testid="ws-offline-banner"
		class="border-b border-red-900/80 bg-red-500/10 px-4 py-1.5 flex items-center gap-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-red-300"
	>
		<span class="h-1.5 w-1.5 shrink-0 rounded-full bg-red-400 animate-pulse"></span>
		<span>Connection lost — reconnecting to Forven websocket…</span>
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
				on:click={() => openModal('trading-reset')}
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
			<span class="h-1.5 w-1.5 shrink-0 rounded-full bg-sc-ink animate-pulse"></span>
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

<!-- FE-05: this confirm gates Emergency Halt (closes every open position at
     market) and the paper->live mode switch, but its scrim carried
     `pointer-events-none` — so it was a picture of a modal, not a modal. Clicks
     landed on the controls BEHIND it, including the very buttons it was asking
     about, and it trapped neither focus nor Escape. Scrim now takes pointer
     events, the dialog is announced as modal, Escape cancels, and focus starts on
     Cancel so a stray Enter can never confirm a destructive action. -->
{#if modalOpen && modalAction}
	<!-- svelte-ignore a11y-click-events-have-key-events -->
	<!-- svelte-ignore a11y-no-static-element-interactions -->
	<div class="fixed inset-0 z-[10010] bg-sc-bg/80 backdrop-blur-[1px] flex items-center justify-center p-4" on:click={() => closeModal()}>
		<div
			class="rounded-md w-full max-w-md border border-sc-line2 bg-sc-panel p-4 space-y-3 shadow-2xl"
			role="dialog"
			aria-modal="true"
			aria-labelledby="global-control-modal-title"
			tabindex="-1"
			on:click|stopPropagation
		>
			<h3 id="global-control-modal-title" class={`text-sm font-bold uppercase tracking-wider ${modalDanger ? 'text-red-400' : 'text-sc-ink'}`}>{modalTitle}</h3>
			<p class="text-xs text-sc-ink2 leading-relaxed">{modalMessage}</p>
			{#if actionError}
				<div class="rounded-md text-xs border border-red-900 bg-red-500/5 text-red-400 px-2.5 py-1.5">{actionError}</div>
			{/if}
			<div class="flex justify-end gap-2 pt-1">
				<button
					bind:this={cancelButton}
					class="rounded-md px-3 py-1.5 text-[12px] border border-sc-line2 text-sc-ink2 hover:text-sc-ink hover:bg-sc-raise transition-colors"
					on:click={() => closeModal()}
				>
					Cancel
				</button>
				<button
					class={`rounded-md px-3 py-1.5 text-[12px] border transition-colors ${modalDanger ? 'border-red-900 text-red-400 hover:bg-red-500 hover:border-red-500 hover:text-sc-ink' : 'border-sc-ink text-sc-ink hover:bg-sc-ink hover:text-black'}`}
					on:click={confirmModal}
					disabled={actionBusy}
				>
					{actionBusy ? 'Working...' : 'Confirm'}
				</button>
			</div>
		</div>
	</div>
{/if}
