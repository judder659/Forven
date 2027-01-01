<script lang="ts">
	import '../app.css';
	// The app's type: IBM Plex, bundled so every page renders the same offline.
	import '@fontsource/ibm-plex-sans/latin-400.css';
	import '@fontsource/ibm-plex-sans/latin-500.css';
	import '@fontsource/ibm-plex-sans/latin-600.css';
	import '@fontsource/ibm-plex-sans-condensed/latin-500.css';
	import '@fontsource/ibm-plex-sans-condensed/latin-600.css';
	import '@fontsource/ibm-plex-mono/latin-400.css';
	import '@fontsource/ibm-plex-mono/latin-500.css';
	import { page } from '$app/stores';
	import { onMount, onDestroy, tick } from 'svelte';
	import { get } from 'svelte/store';
	import { checkHealth } from '$lib/api';
	import { ApiError } from '$lib/api/core';
	import { checkAccess, type DashboardAccess as AccessStatus } from '$lib/api/browserAccess';
	import DashboardAccess from '$lib/components/DashboardAccess.svelte';
	import type { LayoutData } from './$types';
	import { readSettings, refreshSettings, settingsRevision } from '$lib/settings/read';
	import { backendConnected } from '$lib/stores';
	import { bootstrapActiveProcesses } from '$lib/stores/processTracker';
	import { startHeartbeat, stopHeartbeat } from '$lib/stores/heartbeat';
	import { connectForvenWs, disconnectForvenWs, forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { startNotificationRouter, stopNotificationRouter } from '$lib/stores/notificationRouter';
	import { loadNotificationPrefs } from '$lib/stores/notificationPrefs';
	import { hydrateBackendNotifications, invalidateNotificationConnection } from '$lib/stores/toasts';
	import { shouldMarkBackendDisconnected } from '$lib/utils/connectionHealth';
	import Sidebar from '$lib/components/Sidebar.svelte';
	import GlobalControlStrip from '$lib/components/forven/GlobalControlStrip.svelte';
	import LaunchBanner from '$lib/components/LaunchBanner.svelte';
	import RiskDisclaimerBanner from '$lib/components/RiskDisclaimerBanner.svelte';
	import AgentProviderBanner from '$lib/components/AgentProviderBanner.svelte';
	import ThroughputSuggestionBanner from '$lib/components/ThroughputSuggestionBanner.svelte';
	import ConnectionHealthBanner from '$lib/components/ConnectionHealthBanner.svelte';
	import UpdateBanner from '$lib/components/UpdateBanner.svelte';
	import WhatsNewPanel from '$lib/components/updates/WhatsNewPanel.svelte';
	import AfterUpdateCard from '$lib/components/updates/AfterUpdateCard.svelte';
	import AIChatPanel from '$lib/components/AIChatPanel.svelte';
	import { chatUnreadCount } from '$lib/stores/chatStore';
	import { assistantUI, closeAssistant, toggleAssistant } from '$lib/stores/assistantUI';
	import { setRoute } from '$lib/stores/pageContext';
	import SetupWizardModal from '$lib/components/wizard/SetupWizardModal.svelte';
	import { wizardOpen, openWizard } from '$lib/stores/setupWizard';
	import SettingsSaveBar from '$lib/components/settings/shell/SettingsSaveBar.svelte';
	import { originalValues, pendingValues } from '$lib/settings/dirty';

	export let data: LayoutData;
	let noticesOpen = false;
	let providerWarning = false;
	let interruptedRuns = false;
	// Reading comparison history needs no provider. Global service warnings
	// still apply to other work running on this profile.
	$: readingHistory = $page.url.pathname === '/agents'
		&& $page.url.searchParams.get('tab')?.trim().toLowerCase() === 'discoveries';
	$: noticeCount = Number(providerWarning) + Number(interruptedRuns);
	$: if (!noticeCount) noticesOpen = false;
	let connectionStatus = 'checking';
	let pollersActive = false;
	let wsChannelActive = false;
	let processesBootstrapped = false;
	let wizardSettings: Record<string, unknown> | null = null;
	let disposed = false;
	let setupChecked = false;
	let settingsReadFailed = false;
	let latestRead = 0;
	let settingsLoaded: Promise<void> = Promise.resolve();
	let deniedAccess: AccessStatus | null = null;
	let checkingAccess = false;
	let accessCheckStartedAt = -Infinity;

	async function recheckOperatorAccess(minInterval = 0): Promise<void> {
		const now = Date.now();
		if (disposed || deniedAccess || checkingAccess || now - accessCheckStartedAt < minInterval) return;
		checkingAccess = true;
		accessCheckStartedAt = now;
		try {
			const access = await checkAccess();
			if (!disposed && access && !access.granted) {
				deniedAccess = access;
				resetNotificationConnection();
				stopNotificationRouter();
			}
		} finally {
			checkingAccess = false;
		}
	}

	async function reloadWizardSettings(): Promise<void> {
		const id = ++latestRead;
		try {
			const s = await readSettings();
			if (disposed || id !== latestRead) return;
			wizardSettings = s as unknown as Record<string, unknown>;
			settingsReadFailed = false;
			if (!setupChecked && wizardSettings.setup_wizard_completed_at == null) openWizard();
			setupChecked = true;
		} catch (error) {
			if (disposed || id !== latestRead) return;
			settingsReadFailed = true;
			if (error instanceof ApiError && [401, 403].includes(error.status)) void recheckOperatorAccess();
		}
	}

	async function refreshWizard(): Promise<void> {
		refreshSettings();
		await settingsLoaded;
	}

	$: saveBarValues = { ...$originalValues, ...$pendingValues };

	const TITLE_OVERRIDES: Record<string, string> = {
		'/': 'Dashboard',
		'/data': 'Data',
		'/all-trades': 'All Trades',
		'/pnl-calendar': 'PnL Calendar',
		'/paper-trades': 'Paper Trades',
		'/live-trades': 'Live Trades',
		'/risk': 'Risk',
		'/lab': 'The Forge',
		'/backtest/new': 'Manual Backtest',
		'/lab/backtests': 'Backtest history',
		'/pipeline': 'Pipeline',
		'/approval': 'Approvals',
		'/brain': 'Brain',
		'/strategy-creator': 'Strategy creator',
		'/bot-factory': 'Bot Factory',
		'/bot-factory/arena': 'Bot Arena',
		'/bot-factory/editor': 'Bot editor',
		'/agents': 'Agents',
		'/diagnostics': 'Diagnostics',
		'/integrations': 'Integrations',
		'/integrations/mcp': 'Integrations',
		'/settings': 'Settings',
	};

	const DESCRIPTION_OVERRIDES: Record<string, string> = {
		'/': 'Live trading command center with telemetry, strategy health, and portfolio signals.',
		'/data': 'Market data health, every stored series, downloads, jobs and storage.',
		'/all-trades': 'Full trade ledger across all statuses (open, closed, failed) with filtering and manual cleanup of phantom trades.',
		'/pnl-calendar': 'Review daily and weekly P&L before or after fees and funding. Select a day to inspect its closed trades.',
		'/paper-trades': 'Monitor paper trading sessions with manual controls, chart overlays, signals, and execution history — simulated fills only.',
		'/live-trades': 'Check exchange status and manage deployed positions on the verified network.',
		'/risk': 'Monitor drawdown, kill-switch state, and live portfolio risk guardrails.',
		'/lab': 'Build, scan, and run the 24/7 autopilot lifecycle for strategy development.',
		'/agents': 'Review agent health, workloads, and orchestration status.',
		'/diagnostics': 'Health checks, cost rollups, and resumable runs for the Forven runtime.',
		'/integrations': 'Connect AI clients to Forven and manage external MCP tool servers for agents.',
		'/integrations/mcp': 'Connect AI clients to Forven and manage external MCP tool servers for agents.',
		'/settings': 'Configure execution, API keys, alerts, and platform preferences for Forven.',
	};

	function titleCase(value: string): string {
		return value
			.split(/[-_]/g)
			.filter(Boolean)
			.map((part) => part.charAt(0).toUpperCase() + part.slice(1))
			.join(' ');
	}

	function resolvePageTitle(pathname: string): string {
		if (TITLE_OVERRIDES[pathname]) return TITLE_OVERRIDES[pathname];
		const segments = pathname.split('/').filter(Boolean);
		if (!segments.length) return 'Dashboard';
		if (segments.some((segment) => segment.startsWith('['))) return 'Detail';
		if (segments[0] === 'bot-factory' && segments.length >= 2) return 'Bot details';
		const leaf = segments[segments.length - 1];
		if (/^\d+$/.test(leaf)) return `${titleCase(segments[segments.length - 2] ?? 'Detail')} Detail`;
		if (segments[0] === 'lab' && segments[1] === 'strategy') return 'Strategy details';
		if (segments[0] === 'tasks' && segments.length >= 2) return 'Run Detail';
		if (segments[0] === 'integrations') return 'Integrations';
		return titleCase(leaf);
	}

	function resolvePageDescription(pathname: string): string {
		if (pathname.startsWith('/lab/strategy/')) return 'Review results, gate decisions, trade history and the next step for a strategy.';
		if (pathname.startsWith('/tasks/') && pathname !== '/tasks/') return 'Inspect a single agent run with its audit trail, tool calls, and execution data.';
		if (pathname.startsWith('/integrations')) return 'Connect AI clients to Forven and manage external MCP tool servers for agents.';
		return DESCRIPTION_OVERRIDES[pathname] ?? 'Forven trading workspace.';
	}

	let supervisedPaper = false;
	$: pageTitle = `${resolvePageTitle($page.url.pathname)} | Forven`;

	// A route can replace the layout title after its data loads. Keep the mode
	// visible even in narrow tabs, for exactly as long as the paper banner exists.
	function labelPaperTab(node: HTMLElement) {
		const doc = node.ownerDocument;
		const prefix = 'Supervised paper | ';
		const refresh = () => {
			if (!doc.title.startsWith(prefix)) doc.title = prefix + (doc.title || 'Forven');
		};
		const observer = new MutationObserver(refresh);
		observer.observe(doc.head, { childList: true, subtree: true, characterData: true });
		refresh();
		return {
			destroy() {
				observer.disconnect();
				if (doc.title.startsWith(prefix)) doc.title = doc.title.slice(prefix.length);
			},
		};
	}
	$: pageDescription = resolvePageDescription($page.url.pathname);
	$: unreadChatCountLabel = $chatUnreadCount > 9 ? '9+' : String($chatUnreadCount);
	let viewport = 1440;
	let toolbarHeight = 0;
	let routeContent: HTMLDivElement;
	let helperTrigger: HTMLButtonElement;
	let helperOpener: HTMLElement | null = null;
	let wasOpen = false;
	$: if (typeof document !== 'undefined' && wasOpen !== $assistantUI.open) {
		wasOpen = $assistantUI.open;
		if (wasOpen) helperOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
		else void restoreHelperFocus();
	}

	async function restoreHelperFocus() {
		await tick();
		const current = document.activeElement;
		if (current && current !== document.body && !current.closest('[data-helper-panel]')) return;
		const opener = helperOpener?.isConnected && helperOpener !== document.body ? helperOpener : helperTrigger;
		opener?.focus({ preventScroll: true });
	}

	async function skipToContent() {
		if (overlay) closeAssistant();
		await tick();
		routeContent?.focus();
	}

	function keepToolbarAccessible(toolbar: HTMLElement) {
		const pick = (event: MouseEvent) => {
			if (overlay && event.target instanceof Element && event.target.closest('button, a') && !helperTrigger?.contains(event.target)) {
				closeAssistant();
			}
		};
		toolbar.addEventListener('click', pick, true);
		return { destroy: () => toolbar.removeEventListener('click', pick, true) };
	}

	let menu: HTMLDialogElement;
	$: compact = viewport - ($assistantUI.open ? $assistantUI.width : 0) < 960;
	$: overlay = $assistantUI.open && viewport - $assistantUI.width < 580;
	$: assistantWidthCss = `min(${$assistantUI.width}px, 92vw)`;
	// Publish the current route (+ inferred page kind) to the assistant on every
	// navigation. Pages enrich this with their entity/visible-data via setPageContext.
	$: setRoute($page.url.pathname);

	function handleGlobalKeydown(e: KeyboardEvent) {
		if ((e.metaKey || e.ctrlKey) && e.key === '/') {
			e.preventDefault();
			toggleAssistant();
		}
	}

	function startPollers(): void {
		if (pollersActive) return;
		startHeartbeat();
		if (!processesBootstrapped) {
			bootstrapActiveProcesses({
				// Compatibility backend does not always expose `/jobs`; rely on
				// explicit trackProcess() calls instead of bootstrap recovery.
				includeJobs: false,
				includeScans: true,
				includeTournaments: false,
			});
			processesBootstrapped = true;
		}
		pollersActive = true;
	}

	function stopPollers(): void {
		if (!pollersActive) return;
		stopHeartbeat();
		pollersActive = false;
	}

	function startWsChannel(): void {
		if (wsChannelActive) return;
		connectForvenWs();
		wsChannelActive = true;
	}

	function stopWsChannel(): void {
		if (!wsChannelActive) return;
		disconnectForvenWs();
		wsChannelActive = false;
	}

	// The heartbeat runs on every page, Settings included: it is the only source
	// of the sidebar badge counts, which otherwise froze (or, on a fresh load,
	// vanished) while Settings was open.
	$: if (typeof window !== 'undefined' && connectionStatus === 'connected') {
		startPollers();
	}

	let healthRetryTimer: ReturnType<typeof setTimeout> | null = null;
	let healthRetryAttempts = 0;
	let healthFailureCount = 0;
	let lastHealthyAt = 0;
	let healthSequence = 0;
	let healthInFlight = false;
	let notificationSocketReady = false;
	let notificationsNeedRefresh = false;

	function notificationSocketConnected() {
		notificationSocketReady = true;
	}

	function resetNotificationConnection() {
		if (notificationsNeedRefresh) return;
		notificationsNeedRefresh = true;
		invalidateNotificationConnection();
	}

	async function attemptHealthCheck() {
		const seq = ++healthSequence;
		healthInFlight = true;
		if (healthRetryTimer !== null) clearTimeout(healthRetryTimer);
		healthRetryTimer = null;
		try {
			const health = await checkHealth();
			if (disposed || seq !== healthSequence) return;
			const recovered = connectionStatus === 'disconnected';
			supervisedPaper = health?.supervised_paper === true && health.mainnet_armed === false;
			backendConnected.set(true);
			if (settingsReadFailed || recovered) refreshSettings();
			if (recovered || notificationsNeedRefresh) {
				notificationsNeedRefresh = false;
				void loadNotificationPrefs();
				void hydrateBackendNotifications();
			}
			connectionStatus = 'connected';
			healthRetryAttempts = 0;
			healthFailureCount = 0;
			lastHealthyAt = Date.now();
		} catch {
			if (disposed || seq !== healthSequence) return;
			const wsStillConnected = get(forvenWsConnected);
			healthFailureCount += 1;
			if (shouldMarkBackendDisconnected({
				wsStillConnected,
				consecutiveFailures: healthFailureCount,
				lastHealthyAt,
			})) {
				if (connectionStatus !== 'disconnected') resetNotificationConnection();
				backendConnected.set(false);
				connectionStatus = 'disconnected';
			} else {
				connectionStatus = wsStillConnected ? 'connected' : 'checking';
			}
			// Retry with exponential backoff
			const delay = Math.min(1000 * Math.pow(2, healthRetryAttempts), 30000);
			healthRetryAttempts++;
			if (healthRetryTimer === null) {
				healthRetryTimer = setTimeout(() => {
					healthRetryTimer = null;
					attemptHealthCheck();
				}, delay);
			}
		} finally {
			if (seq === healthSequence) healthInFlight = false;
		}
	}

	function handleDisconnect() {
		if (disposed) return;
		if (notificationSocketReady) {
			notificationSocketReady = false;
			resetNotificationConnection();
		}
		if (!healthInFlight && healthRetryTimer === null) void attemptHealthCheck();
		// The liveness endpoint is public. A failed socket can also mean that
		// the server restarted with different keys.
		void recheckOperatorAccess(10_000);
	}

	function handleReconnect() {
		// On WS reconnect, re-check health and restart pollers
		connectionStatus = 'checking';
		notificationsNeedRefresh = false;
		attemptHealthCheck();
		refreshSettings();
		// The backend may have restarted with switches changed elsewhere.
		void loadNotificationPrefs();
		void hydrateBackendNotifications();
	}

	onMount(() => {
		if (!data.access?.granted) return;
		startWsChannel();
		void loadNotificationPrefs();
		void hydrateBackendNotifications();
		startNotificationRouter();
		attemptHealthCheck();
		const unsubscribe = settingsRevision.subscribe(() => {
			settingsLoaded = reloadWizardSettings();
		});
		if (typeof window !== 'undefined') {
			window.addEventListener('forven:connected', notificationSocketConnected);
			window.addEventListener('forven:disconnected', handleDisconnect);
			window.addEventListener('forven:reconnected', handleReconnect);
			window.addEventListener('keydown', handleGlobalKeydown);
		}
		return unsubscribe;
	});

	onDestroy(() => {
		disposed = true;
		stopPollers();
		stopWsChannel();
		stopNotificationRouter();
		if (healthRetryTimer !== null) {
			clearTimeout(healthRetryTimer);
			healthRetryTimer = null;
		}
		if (typeof window !== 'undefined') {
			window.removeEventListener('forven:connected', notificationSocketConnected);
			window.removeEventListener('forven:disconnected', handleDisconnect);
			window.removeEventListener('forven:reconnected', handleReconnect);
			window.removeEventListener('keydown', handleGlobalKeydown);
		}
	});

</script>

<svelte:window bind:innerWidth={viewport} />
<svelte:head>
	<title>{pageTitle}</title>
	<meta name="description" content={pageDescription} />
</svelte:head>

{#if !data.access?.granted}
	<DashboardAccess access={data.access} />
{:else}
<a href="#page-content" on:click|preventDefault={skipToContent}
	class="sr-only focus:not-sr-only focus:fixed focus:left-2 focus:top-2 focus:z-[10001] focus:rounded-md focus:bg-sc-ink focus:p-3 focus:text-sc-bg">
	Skip to page content
</a>
<!-- When the assistant is open, the app shell pads right by the panel width so
     the page pushes over and stays usable next to the chat (no dimming overlay).
     assistantWidthCss mirrors the panel's resizable width capped at 92vw. -->
<div
	class="flex h-dvh bg-sc-bg text-sc-ink font-sans overflow-hidden selection:bg-sc-ink selection:text-black"
	style="transition: padding-right 200ms ease;"
	style:padding-right={$assistantUI.open && !overlay ? assistantWidthCss : '0px'}
>
	{#if compact}
		<dialog bind:this={menu} aria-label="Workspace menu" class="m-0 h-dvh max-h-none bg-sc-bg text-sc-ink backdrop:bg-black/60">
			<div class="flex h-full flex-col overflow-hidden">
				<button class="terminal-button m-2" on:click={() => menu.close()}>Close menu</button>
				<div class="min-h-0 flex-1"><Sidebar {connectionStatus} onNavigate={() => menu.close()} /></div>
			</div>
		</dialog>
	{:else}
		<Sidebar {connectionStatus} />
	{/if}

	<!-- Main Content: z-0 keeps every page z-index, modals included, below the
	     fixed chrome after it (toasts, assistant, wizard, save bar).
	     The sidebar has no z-index and comes first, so page overlays cover it. -->
	<main class="flex-1 min-w-0 bg-sc-bg flex flex-col relative z-0">
		<div class="shrink-0" use:keepToolbarAccessible bind:clientHeight={toolbarHeight}>
			<div class="max-h-[25dvh] overflow-auto">
				{#if supervisedPaper}
					<div use:labelPaperTab class="flex flex-wrap items-center gap-x-3 border-b border-sc-line2 bg-sc-panel2 px-3 py-1.5 text-xs text-sc-ink2" data-testid="supervised-paper">
						<strong class="text-sc-accent">Supervised paper</strong>
						<span>Simulated trades · Held-back tests stay sealed</span>
					</div>
				{/if}
				{#if deniedAccess}
					<div role="alert" class="flex flex-wrap items-center gap-2 px-3 py-2 text-xs text-amber-300">
						<span>Dashboard operator access has changed.</span>
						<button type="button" class="terminal-button" on:click={() => window.location.reload()}>
							{deniedAccess.configured ? 'Sign in again' : 'Review access keys'}
						</button>
					</div>
				{:else if settingsReadFailed}
					<div role="alert" class="flex flex-wrap items-center gap-2 px-3 py-2 text-xs text-amber-300">
						<span>Setup and exchange status are unavailable. Check your connection before trading.</span>
						<button type="button" class="terminal-button" on:click={refreshWizard}>Retry setup</button>
					</div>
				{/if}
				<RiskDisclaimerBanner armed={!deniedAccess && !settingsReadFailed && typeof wizardSettings?.mainnet_armed === 'boolean' ? wizardSettings.mainnet_armed : null} />
				<UpdateBanner />
				{#if !readingHistory && ['/agents', '/brain'].includes($page.url.pathname) && !['providers', 'health'].includes($page.url.searchParams.get('tab') ?? '')}
					<AgentProviderBanner />
				{/if}
				<ThroughputSuggestionBanner />
				<div class="grid xl:grid-cols-[repeat(auto-fit,minmax(min(100%,425px),1fr))]">
					<ConnectionHealthBanner expanded={noticesOpen} bind:showWarning={providerWarning} />
					<LaunchBanner expanded={noticesOpen} bind:visible={interruptedRuns} />
				</div>
			</div>
			<GlobalControlStrip>
				<svelte:fragment slot="navigation">
					{#if compact}
						<button aria-haspopup="dialog" class="text-sm text-sc-ink2" on:click={() => menu.showModal()}>☰ Menu</button>
					{/if}
				</svelte:fragment>
				<svelte:fragment slot="notices">
					{#if noticeCount}
						<button type="button" aria-expanded={noticesOpen} on:click={() => (noticesOpen = !noticesOpen)}
							class="inline-flex items-center gap-1.5 py-1 text-[13px] text-amber-200 hover:underline"
							title={[providerWarning && 'AI provider degraded', interruptedRuns && 'Interrupted runs'].filter(Boolean).join(' · ')}>
							Notices ({noticeCount})
						</button>
					{/if}
				</svelte:fragment>
				<button
					bind:this={helperTrigger}
					on:click={toggleAssistant}
					class:hidden={overlay}
					class="relative flex h-7 w-7 items-center justify-center rounded-md border border-sc-line2 text-sc-accent hover:bg-sc-raise"
					aria-label={$assistantUI.open ? 'Close Forven Helper' : 'Open Forven Helper'}
					title={$assistantUI.open ? 'Close Forven Helper (Ctrl+/)' : 'Open Forven Helper (Ctrl+/)'}
				>
					{#if $assistantUI.open}
						<svg xmlns="http://www.w3.org/2000/svg" class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
							<path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
						</svg>
					{:else}
						<svg xmlns="http://www.w3.org/2000/svg" class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
							<path stroke-linecap="round" stroke-linejoin="round" d="M8 10h.01M12 10h.01M16 10h.01M9 16H5a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v8a2 2 0 01-2 2h-5l-5 5v-5z" />
						</svg>
					{/if}

					{#if !$assistantUI.open && $chatUnreadCount > 0}
						<span
							class="absolute -top-1 -right-1 min-w-[1.25rem] h-5 px-1 bg-red-500 text-[10px] font-bold text-sc-ink flex items-center justify-center"
							aria-label={`${$chatUnreadCount} unread chat replies`}
						>
							{unreadChatCountLabel}
						</span>
					{/if}
				</button>
			</GlobalControlStrip>
		</div>
		<div id="page-content" bind:this={routeContent} tabindex="-1" inert={overlay}
			class="flex-1 min-h-0 overflow-auto focus-visible:outline focus-visible:outline-1 focus-visible:outline-sc-accent">
			<slot />
		</div>
	</main>
</div>

<AIChatPanel topInset={overlay ? toolbarHeight : 0} />

<WhatsNewPanel />
<AfterUpdateCard />

{#if wizardSettings && $wizardOpen}
	<SetupWizardModal settings={wizardSettings} onSettingsUpdated={refreshWizard} />
{/if}

<!--
	SaveBar lives at the layout so the wizard (rendered above its own scrim at
	z-[100]) doesn't hide it. Wrapped in a z-[110] shim so the internal fixed
	bar beats the scrim. Invisible when dirtyFields is empty.
-->
<div class="relative z-[110]" inert={overlay} style:--helper-space={$assistantUI.open && !overlay ? assistantWidthCss : '0px'}>
	<SettingsSaveBar currentValues={saveBarValues} />
</div>
{/if}
