<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { page } from '$app/stores';
	import { beforeNavigate, goto } from '$app/navigation';
	import {
		getForvenSchedulerJobs,
		getProviderHealth,
		updateForvenSchedulerJob,
		type ForvenSchedulerJob,
		type ProviderHealthResponse,
	} from '$lib/api';
	import {
		dismissAgentRun,
		forEachRun,
		getAgentActivity,
		getAgentFleet,
		getAgentYield,
		resumeAgentRun,
		setAgentEnabled,
		type ActivityRun,
		type AgentFleet,
		type AgentYield,
		type FleetAgent,
		type FleetWindow,
	} from '$lib/api/agentsHub';
	import { forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { addToast } from '$lib/stores/processTracker';
	import { createPoller, type Poller } from '$lib/utils/polling';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { buildAttention, type AttentionAction, type AttentionItem } from '$lib/utils/agentsHub/attention';
	import { agentJob } from '$lib/utils/agentsHub/agents';
	import { plural } from '$lib/utils/agentsHub/format';
	import { fleetHeadline } from '$lib/utils/agentsHub/headline';
	import { summarizeYield } from '$lib/utils/agentsHub/yield';
	import { ago } from '$lib/utils/forge/time';
	import { runReview } from '$lib/utils/agentsHub/runReview';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { systemModeDescription } from '$lib/stores/operatorReview';
	import AgentNetwork from '$lib/components/agents/AgentNetwork.svelte';
	import AgentAvatar from '$lib/components/agents/AgentAvatar.svelte';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import AgentBrief from '$lib/components/agents/AgentBrief.svelte';
	import ActivityFeed from '$lib/components/agents/ActivityFeed.svelte';
	import ActiveMissions from '$lib/components/agents/ActiveMissions.svelte';
	import ResearchOutput from '$lib/components/agents/ResearchOutput.svelte';
	import AgentDrawer from '$lib/components/agents/AgentDrawer.svelte';
	import AgentRoster from '$lib/components/agents/AgentRoster.svelte';
	import MainnetResearch from '$lib/components/agents/MainnetResearch.svelte';
	import NeedsYouPanel from '$lib/components/agents/NeedsYouPanel.svelte';
	import DecisionsPanel from '$lib/components/approvals/DecisionsPanel.svelte';
	import PaperPortfolioView from '$lib/components/agents/discoveries/PaperPortfolioView.svelte';
	import DiscoveriesView from '$lib/components/agents/discoveries/DiscoveriesView.svelte';
	import BrainMissionsPanel from '$lib/components/agents/missions/BrainMissionsPanel.svelte';
	import MissionControl from '$lib/components/agents/missions/MissionControl.svelte';
	import { accessDenied } from '$lib/components/agents/missions/display';
	import MissionsView from '$lib/components/agents/missions/MissionsView.svelte';
	import RunsView from '$lib/components/agents/RunsView.svelte';
	import SchedulesView from '$lib/components/agents/SchedulesView.svelte';
	import YieldPanel from '$lib/components/agents/YieldPanel.svelte';
	import SetupAgentModels from '$lib/components/agents/setup/SetupAgentModels.svelte';
	import SetupProviders from '$lib/components/agents/setup/SetupProviders.svelte';
	import SetupShortlist from '$lib/components/agents/setup/SetupShortlist.svelte';
	import { agentsConfig, failoverContext } from '$lib/stores/agentsConfig';

	// ---- Tabs (?tab=). Old ids keep working: roster → overview, tasks = Runs,
	// routing = Agent models, models = Shortlist, health = Providers.
	type Tab = 'overview' | 'missions' | 'discoveries' | 'tasks' | 'schedules' | 'routing' | 'providers' | 'models';
	type SetupTab = 'routing' | 'providers' | 'models';
	const SETUP: Array<{ id: SetupTab; label: string; help: string }> = [
		{ id: 'routing', label: 'Agent models', help: 'Who runs on which model' },
		{ id: 'providers', label: 'Providers', help: 'Connections and their health' },
		{ id: 'models', label: 'Shortlist', help: 'Models listed first' },
	];
	const SETUP_IDS = new Set<string>(SETUP.map((item) => item.id));
	const NAV: Array<{ id: Exclude<Tab, SetupTab>; label: string }> = [
		{ id: 'overview', label: 'Overview' },
		{ id: 'missions', label: 'Missions' },
		{ id: 'discoveries', label: 'Discoveries' },
		{ id: 'tasks', label: 'Runs' },
		{ id: 'schedules', label: 'Schedules' },
	];

	function normalizeTab(value: string | null): Tab {
		const tab = String(value ?? '').trim().toLowerCase();
		if (tab === 'missions') return 'missions';
		if (tab === 'discoveries') return 'discoveries';
		if (tab === 'tasks' || tab === 'runs') return 'tasks';
		if (tab === 'schedules') return 'schedules';
		if (tab === 'health') return 'providers';
		if (tab === 'setup') return 'routing';
		if (SETUP_IDS.has(tab)) return tab as SetupTab;
		return 'overview';
	}

	$: activeTab = normalizeTab($page.url.searchParams.get('tab'));
	$: missionId = $page.url.searchParams.get('missionId');
	let mainnet: MainnetResearch | undefined;
	let activeMissions: ActiveMissions | undefined;
	let research: MainnetResearchStatus | null = null;
	let missionCount = 0;
	let canDraft = false;
	let infoDialog: HTMLDialogElement;
	let info: 'mode' | 'reviewer' = 'mode';
	let missions: MissionsView | undefined;
	let missionControl: MissionControl | undefined;
	let shell: HTMLDivElement;
	let discoveries: DiscoveriesView | undefined;
	let paperView: PaperPortfolioView | undefined;
	let runs: RunsView | undefined;
	$: paper = $page.url.searchParams.get('paper') === '1' || $page.url.searchParams.has('proposal');
	$: inSetup = SETUP_IDS.has(activeTab);
	$: returnPath = $page.url.searchParams.get('from');
	let lastSetup: SetupTab = 'routing';
	$: if (inSetup) lastSetup = activeTab as SetupTab;

	// Setup's Routing and Models tabs unmount on switch, taking unsaved edits
	// with them; they report dirty state so switching away asks first.
	let routingDirty = false;
	let modelsDirty = false;
	$: setupDirty = (activeTab === 'routing' && routingDirty) || (activeTab === 'models' && modelsDirty);
	let leaveUrl: URL | null = null;
	let leaveConfirmed = false;

	function setSavedThrough(day: string) {
		const url = new URL($page.url);
		if (day) url.searchParams.set('savedThrough', day);
		else url.searchParams.delete('savedThrough');
		void goto(url, { replaceState: true, keepFocus: true, noScroll: true });
	}

	function go(tab: string, selectedMission?: string) {
		const target = tab === 'setup' ? lastSetup : tab;
		const url = new URL($page.url);
		for (const param of ['tab', 'status', 'agent', 'model', 'role', 'missionId', 'finding', 'savedThrough', 'paper', 'proposal', 'version', 'observation', 'paperCursor', 'decision']) url.searchParams.delete(param);
		if (target !== 'overview') url.searchParams.set('tab', target);
		if (selectedMission) url.searchParams.set('missionId', selectedMission);
		const dest = `${url.pathname}${url.search}`;
		if (dest === `${$page.url.pathname}${$page.url.search}`) return;
		if (target !== activeTab) {
			if (setupDirty && !confirm('You have unsaved changes on this tab. Switch and discard them?')) return;
			routingDirty = false;
			modelsDirty = false;
		}
		// View all can be far below the fold in the app’s own scroll container.
		if (target === 'missions' && !selectedMission) shell.scrollIntoView?.({ block: 'start' });
		void goto(dest, { keepFocus: true, noScroll: true });
	}

	beforeNavigate((navigation) => {
		if (leaveConfirmed) {
			leaveConfirmed = false;
			return;
		}
		if (!setupDirty && !missions?.hasChanges()) return;
		const to = navigation.to?.url ?? null;
		if (to && to.pathname === $page.url.pathname && normalizeTab(to.searchParams.get('tab')) === activeTab
			&& (activeTab !== 'missions' || to.searchParams.get('missionId') === missionId)) return;
		navigation.cancel();
		leaveUrl = to;
	});

	function confirmLeave() {
		const url = leaveUrl;
		leaveUrl = null;
		if (!url) return;
		leaveConfirmed = true;
		void goto(url);
	}

	// ---- Window (24h / 7d), remembered per browser.
	const WINDOW_KEY = 'forven.agents.window';
	let windowKey: FleetWindow = '24h';
	function readWindow(): FleetWindow {
		try {
			return localStorage.getItem(WINDOW_KEY) === '7d' ? '7d' : '24h';
		} catch {
			return '24h';
		}
	}
	function setWindow(next: FleetWindow) {
		if (next === windowKey) return;
		windowKey = next;
		try {
			localStorage.setItem(WINDOW_KEY, next);
		} catch {
			// Private windows and blocked storage: the choice lasts this visit.
		}
		// Avoid labelling the last 24 hours as seven days while a request settles.
		fleet = null;
		yieldData = null;
		lastLoadedAt = null;
		fleetError = null;
		yieldError = null;
		fleetLoading = true;
		yieldLoading = true;
		void loadFleet();
		void loadYield();
	}

	// ---- Data.
	let fleet: AgentFleet | null = null;
	let fleetLoading = true;
	let fleetError: string | null = null;
	let lastLoadedAt: string | null = null;
	let activity: ActivityRun[] = [];
	let activityRequest = 0;
	let activityLoading = true;
	let activityError: string | null = null;
	let yieldData: AgentYield | null = null;
	let yieldLoading = true;
	let yieldError: string | null = null;
	let providers: ProviderHealthResponse | null = null;
	let providersLoaded = false;
	let providersError: string | null = null;
	let providerRequest = 0;
	let fleetRequest = 0;
	let yieldRequest = 0;
	let jobs: ForvenSchedulerJob[] = [];
	let jobsLoading = true;
	let jobsError: string | null = null;
	let jobsRequest = 0;
	let now = Date.now();

	async function loadFleet() {
		const request = ++fleetRequest;
		try {
			const next = await getAgentFleet(windowKey);
			if (request !== fleetRequest) return;
			fleet = next;
			fleetError = null;
			lastLoadedAt = next.generated_at;
		} catch (error) {
			if (request !== fleetRequest) return;
			if (accessDenied(error)) fleet = null;
			fleetError =
				error instanceof Error && /404|Not Found/i.test(error.message)
					? 'The agent summary is not available from the server. Restart Forven after an update to load it.'
					: error instanceof Error
						? error.message
						: 'Could not load the agents.';
		} finally {
			if (request === fleetRequest) fleetLoading = false;
		}
	}

	async function loadActivity() {
		const request = ++activityRequest;
		try {
			const next = await getAgentActivity(40);
			if (request !== activityRequest) return;
			activity = next;
			activityError = null;
		} catch (error) {
			if (request !== activityRequest) return;
			if (accessDenied(error)) activity = [];
			activityError = error instanceof Error ? error.message : 'Could not load recent runs.';
		} finally {
			if (request === activityRequest) activityLoading = false;
		}
	}

	async function loadYield() {
		const request = ++yieldRequest;
		try {
			const next = await getAgentYield(windowKey === '7d' ? 7 : 1);
			if (request !== yieldRequest) return;
			yieldData = next;
			yieldError = null;
		} catch (error) {
			if (request !== yieldRequest) return;
			if (accessDenied(error)) yieldData = null;
			yieldError = error instanceof Error ? error.message : 'Could not load what the agents produced.';
		} finally {
			if (request === yieldRequest) yieldLoading = false;
		}
	}

	async function loadProviders() {
		const request = ++providerRequest;
		try {
			const next = await getProviderHealth();
			if (request !== providerRequest) return;
			providers = next;
			providersLoaded = true;
			providersError = null;
		} catch (error) {
			if (request !== providerRequest) return;
			providers = null;
			providersLoaded = false;
			providersError = error instanceof Error ? error.message : 'Check the server connection.';
		}
	}

	async function loadJobs() {
		const request = ++jobsRequest;
		jobsLoading = true;
		try {
			const next = await getForvenSchedulerJobs();
			if (request !== jobsRequest) return;
			jobs = next;
			jobsError = null;
		} catch (error) {
			if (request !== jobsRequest) return;
			if (accessDenied(error)) jobs = [];
			jobsError = error instanceof Error ? error.message : 'Could not load background jobs.';
		} finally {
			if (request === jobsRequest) jobsLoading = false;
		}
	}

	async function refreshLive() {
		await Promise.all([loadFleet(), loadActivity()]);
	}

	async function refreshAll() {
		await Promise.all([loadFleet(), loadActivity(), loadYield(), loadProviders(), loadJobs()]);
	}

	let realtime: RealtimeRefreshController | null = null;
	let pollers: Poller[] = [];
	let clock: ReturnType<typeof setInterval> | null = null;
	let pollStart: ReturnType<typeof setTimeout> | null = null;
	let mounted = false;

	onMount(() => {
		windowKey = readWindow();
		mounted = true;
	});

	// Reading operator history is independent of provider discovery, roster
	// health and scheduling. Resume the shared feeds when leaving this tab.
	$: if (mounted) {
		if (activeTab === 'discoveries') stopFleetUpdates();
		else startFleetUpdates();
	}

	function startFleetUpdates() {
		if (realtime) return;
		void refreshAll();
		void agentsConfig.load();
		// Task events refresh at once; the slow poll also runs while the stream is
		// up, because a pause, a job failure or a stuck run sends no task event.
		realtime = createRealtimeRefresh(refreshLive, {
			seeded: true,
			fallbackMs: 45_000,
			wsDebounceMs: 1500,
			wsEvents: ['task_queued', 'task_status_changed', 'task_completed', 'task_failed', 'strategy_transition'],
			pollWhenWsOfflineOnly: false,
		});
		realtime.start();
		pollers = [createPoller(loadProviders, 60_000), createPoller(loadJobs, 60_000), createPoller(loadYield, 300_000)];
		// start() fires at once and skips hidden tabs, so the first loads run above
		// and the pollers take over a minute later.
		pollStart = setTimeout(() => pollers.forEach((poller) => poller.start()), 60_000);
		clock = setInterval(() => (now = Date.now()), 5_000);
	}

	function stopFleetUpdates() {
		realtime?.stop();
		realtime = null;
		if (pollStart) clearTimeout(pollStart);
		pollers.forEach((poller) => poller.stop());
		pollers = [];
		if (clock) clearInterval(clock);
	}

	onDestroy(stopFleetUpdates);

	// ---- Derived views.
	$: agents = fleet?.agents ?? [];
	$: names = Object.fromEntries(agents.map((agent) => [agent.id, agent.name]));
	$: attention = fleet ? buildAttention(fleet, providers, now) : [];
	// Pending approvals (DecisionsPanel) count toward "Needs you".
	let decisionCount: number | null = null;
	let decisions: DecisionsPanel | undefined;
	$: decisionParam = $page.url.searchParams.get('decision');
	$: decisionFocus = decisionParam && /^[1-9][0-9]*$/.test(decisionParam) && Number.isSafeInteger(Number(decisionParam)) ? Number(decisionParam) : null;
	$: yieldSummaries = yieldData ? summarizeYield(yieldData) : [];
	$: issueCount = providersLoaded && !fleetError && decisionCount !== null ? attention.length + decisionCount : null;
	$: headline = fleet
		? fleetHeadline({
				fleet,
				yieldTop: yieldSummaries[0] ?? null,
				producerName: yieldSummaries[0] ? (names[yieldSummaries[0].agentId] ?? yieldSummaries[0].agentId) : null,
				attention: issueCount,
			})
		: [];
	$: autonomy = fleet?.autonomy?.mode ?? null;
	$: modeLabel = autonomy === 'auto' ? 'Full Auto' : autonomy === 'semi_auto' ? 'Semi-auto' : autonomy === 'manual' ? 'Manual' : 'Mode unavailable';
	$: if (activeTab !== 'overview') {
		research = null;
		decisionCount = null;
		missionCount = 0;
		canDraft = false;
		if (infoDialog?.open) infoDialog.close();
	}

	// ---- Drawer (?agent= opens it, so a link can point at one agent).
	$: drawerId = activeTab === 'overview' ? ($page.url.searchParams.get('agent') ?? null) : null;
	$: drawerAgent = drawerId ? (agents.find((agent) => agent.id === drawerId) ?? null) : null;
	// The drawer lists every failure group for its agent, not the overview's top few.
	$: drawerAttention =
		drawerAgent && fleet
			? buildAttention(fleet, providers, now, Number.POSITIVE_INFINITY).filter((item) => item.agentId === drawerAgent?.id)
			: [];

	function openAgent(agentId: string) {
		const url = new URL($page.url);
		url.searchParams.set('agent', agentId);
		void goto(`${url.pathname}${url.search}`, { keepFocus: true, noScroll: true });
	}

	function closeAgent() {
		const url = new URL($page.url);
		url.searchParams.delete('agent');
		void goto(`${url.pathname}${url.search}`, { keepFocus: true, noScroll: true, replaceState: true });
	}

	// ---- Actions: every one asks first, says what happens, and reports every failure.
	let confirmSpec: ConfirmSpec | null = null;
	let runRefusal = '';
	let confirmBusy = false;
	let attentionBusy: string | null = null;
	let toggleBusy: string | null = null;

	async function runConfirm() {
		if (!confirmSpec || confirmBusy) return;
		confirmBusy = true;
		try {
			await confirmSpec.run();
			confirmSpec = null;
		} finally {
			confirmBusy = false;
		}
	}

	function reportBulk(verb: string, done: string, result: { ok: number; failed: Array<{ id: number; error: string }> }) {
		runRefusal = result.failed.map(item => `#${item.id} · ${item.error}`).join(' / ');
		if (result.ok > 0) addToast(`${done} ${plural(result.ok, 'run')}.`, 'success');
		if (result.failed.length > 0) {
			addToast(`${plural(result.failed.length, 'run')} could not be ${verb}: ${result.failed[0].error}`, 'error', undefined, 9000);
		}
	}

	function onAttention(event: CustomEvent<{ item: AttentionItem; action: AttentionAction }>) {
		const { item, action } = event.detail;
		const ids = action.ids ?? [];
		const agentName = item.agentId ? (names[item.agentId] ?? item.agentId) : 'Several agents';
		if (action.kind === 'resume' || action.kind === 'dismiss') {
			const kind = action.kind;
			const resume = kind === 'resume';
			runRefusal = '';
			confirmSpec = runReview(kind, ids, [['Agent', agentName], ['Stopped because', item.detail]], async () => {
				const group = fleet && buildAttention(fleet, providers, now, Infinity).find(row => row.key === item.key);
				const current = group?.actions.find(a => a.kind === kind)?.ids ?? [];
				if (group?.detail !== item.detail || !ids.every(id => current.includes(id))) {
					runRefusal = 'The runs changed. Review the group again.';
					return;
				}
				attentionBusy = `${item.key}|${kind}`;
				try {
					reportBulk(resume ? 'resumed' : 'dismissed', resume ? 'Resumed' : 'Dismissed',
						await forEachRun(ids, id => resume ? resumeAgentRun(id) : dismissAgentRun(id)));
					await refreshLive();
				} finally {
					attentionBusy = null;
				}
			});
		} else if (action.kind === 'resume-agent' && action.agentId) {
			const agent = agents.find((candidate) => candidate.id === action.agentId);
			if (agent) askToggle(agent);
		}
	}

	function askToggle(agent: FleetAgent) {
		const pausing = agent.enabled;
		const job = agentJob(agent.id);
		confirmSpec = {
			title: pausing ? `Pause ${agent.name}?` : `Resume ${agent.name}?`,
			warn: pausing
				? `${job.pauseEffect} A run already in progress finishes.`
				: agent.pending > 0
					? `${plural(agent.pending, 'waiting run')} will start as capacity frees up.`
					: 'The agent takes new runs again.',
			rows: [
				['Working now', agent.running.length > 0 ? `“${agent.running[0].title}”` : 'nothing'],
				['Queued', String(agent.pending)],
			],
			cta: pausing ? 'Pause agent' : 'Resume agent',
			danger: pausing,
			run: async () => {
				toggleBusy = agent.id;
				try {
					await setAgentEnabled(agent.id, !pausing);
					addToast(pausing ? `${agent.name} paused.` : `${agent.name} resumed.`, 'success');
					await loadFleet();
				} catch (error) {
					addToast(error instanceof Error ? error.message : 'Could not change the agent.', 'error');
					await loadFleet();
				} finally {
					toggleBusy = null;
				}
			},
		};
	}

	async function saveJob(jobId: string | number, scheduleType?: string, scheduleExpr?: string, enabled?: boolean) {
		const result = await updateForvenSchedulerJob(jobId, scheduleType, scheduleExpr, enabled);
		if (!result?.ok) throw new Error(result?.error || 'The scheduler did not accept the change.');
		addToast('Schedule saved.', 'success');
		await Promise.all([loadJobs(), loadFleet()]);
	}

	function refreshMissions() {
		void missions?.refresh();
		void missionControl?.refresh();
		if (!missionId) {
			void refreshLive();
			void loadYield();
		}
	}

	function refreshPage() {
		void refreshAll();
		void runs?.refresh();
		void decisions?.refresh();
		void mainnet?.refresh();
		void activeMissions?.refresh();
	}

	function showInfo(kind: 'mode' | 'reviewer') {
		info = kind;
		infoDialog.showModal();
	}

	function reveal(id: string) {
		if (infoDialog.open) infoDialog.close();
		const target = document.getElementById(id);
		target?.focus({ preventScroll: true });
		target?.scrollIntoView({ block: 'center' });
	}

	function showNeedsYou() {
		reveal(document.getElementById('decisions') && decisionCount !== 0 ? 'decisions' : 'agent-alerts');
	}
</script>

<svelte:head>
	<title>Agents | Forven</title>
	<meta name="description" content="What every agent is doing, how its runs go, what it produced, and what needs you." />
</svelte:head>

<div class="agents-shell" bind:this={shell}>
	{#if runRefusal}<p role="alert" class="break-words p-3 text-xs text-red-400">{runRefusal}</p>{/if}
	<header class="workspace-header">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<div class="flex min-w-0 items-center gap-2.5">
				<h1>Agents</h1>
				{#if (activeTab === 'missions' && missionId !== null) || activeTab === 'discoveries'}
					<span class="scope">Paper research</span>
				{:else}
					<span class="sync" title={$forvenWsConnected ? 'Streaming task events' : 'Polling for updates'}>
						{$forvenWsConnected ? 'Streaming' : 'Polling'}{#if lastLoadedAt} · {ago(lastLoadedAt, now)}{/if}
					</span>
				{/if}
			</div>
			<div class="actions">
				{#if returnPath && /^\/(?![\\/])/.test(returnPath) && !/[\x00-\x1f]/.test(returnPath)}
					<a class="terminal-button" href={returnPath}>Return to task</a>
				{/if}
				{#if activeTab === 'missions'}
					<button type="button" class="terminal-button inline-flex items-center gap-2" on:click={refreshMissions}><AgentIcon name="refresh" size={15} />Refresh missions</button>
				{:else if activeTab === 'discoveries'}
					<button type="button" class="terminal-button" on:click={() => void (paper ? paperView?.refresh() : discoveries?.refresh())}>{paper ? 'Refresh paper report' : 'Refresh history'}</button>
				{:else}
					{#if autonomy}
						<button type="button" class="mode" title="View autonomy and research permissions" on:click={() => showInfo('mode')}>
							<i class:automatic={autonomy === 'auto'}></i>{modeLabel}
						</button>
					{/if}
					<button type="button" class="icon-btn" title="Refresh" on:click={refreshPage}>
						<AgentIcon name="refresh" /><span class="sr-only">Refresh</span>
					</button>
				{/if}
				<button type="button" class="icon-btn" class:selected={inSetup} aria-label="Agent setup" title="Agent setup" on:click={() => go('setup')}>
					<AgentIcon name="setup" size={18} />
				</button>
				{#if activeTab === 'overview' && canDraft}
					<a class="primary" href="/agents?tab=missions#mission-form-title"><AgentIcon name="plus" />New mission</a>
				{:else if activeTab === 'overview' && research}
					<button type="button" class="primary" on:click={() => reveal('mainnet-research')}><AgentIcon name="discoveries" />Research</button>
				{/if}
			</div>
		</div>
		<div class="navigation">
			<nav aria-label="Agents sections">
				{#each NAV as item (item.id)}
					<button type="button" aria-current={activeTab === item.id ? 'page' : undefined} on:click={() => go(item.id)}>
						<AgentIcon name={item.id} />
						{item.label}
						{#if item.id === 'missions' && activeTab === 'overview' && missionCount > 0}
							<span aria-hidden="true" title="Active missions">{missionCount}</span>
						{:else if item.id === 'tasks' && fleet && fleet.totals.blocked + fleet.totals.failed_open > 0}
							<span title="Blocked or failed runs">{(fleet.totals.blocked + fleet.totals.failed_open).toLocaleString('en-US')}</span>
						{:else if item.id === 'schedules' && fleet && fleet.attention.scheduler.length > 0}
							<span title="Background jobs whose last run failed">{fleet.attention.scheduler.length}</span>
						{/if}
					</button>
				{/each}
			</nav>
			{#if activeTab === 'overview' || (activeTab === 'missions' && missionId === null)}
				<div class="timeframe">
					<span class="sync-mobile">{$forvenWsConnected ? 'Streaming' : 'Polling'}{#if lastLoadedAt} · {ago(lastLoadedAt, now)}{/if}</span>
					<div role="group" aria-label="Window" class="period">
						{#each ['24h', '7d'] as key}
							<button type="button" aria-pressed={windowKey === key} on:click={() => setWindow(key === '7d' ? '7d' : '24h')}>{key}</button>
						{/each}
					</div>
				</div>
			{/if}
		</div>
	</header>

	<div class="pb-10">
		{#if providersError && (activeTab === 'overview' || inSetup)}
			<div class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#e7b24a]/40 px-3.5 py-2 text-[12px] text-[#e7b24a]" role="alert">
				<span>Provider health unavailable. {providersError}</span>
				<button type="button" class="underline" on:click={() => void loadProviders()}>Retry provider check</button>
			</div>
		{/if}
		{#if activeTab === 'overview'}
			<div class="overview">
				{#if fleetError}
					<p class="text-sm text-sc-ink2" role="status">{fleetError}{fleet ? ' Showing the last good read.' : ''}</p>
				{/if}
				<DecisionsPanel bind:this={decisions} researchLink={$page.url.hash === '#decisions'} focusId={decisionFocus} showEmpty={$page.url.hash === '#decisions' || decisionParam !== null} on:count={(event) => (decisionCount = event.detail)} />
				<div class="dashboard-grid">
					{#if fleet}
						<div class="network">
							<AgentNetwork {fleet} reviewerState={research?.active && research.automation?.enabled ? research.automation.state : null}
								initialView={$page.url.searchParams.get('tab') === 'roster' ? 'list' : 'map'}
								on:open={(event) => openAgent(event.detail)} on:reviewer={() => showInfo('reviewer')}>
								<AgentRoster slot="roster" {agents} window={windowKey} {now} {autonomy} failover={$failoverContext}
									loading={fleetLoading} busyAgent={toggleBusy} on:open={(event) => openAgent(event.detail)}
									on:toggle={(event) => askToggle(event.detail)} />
								<AgentBrief slot="brief" {fleet} produced={yieldData} mainnet={research} {headline} issues={issueCount}
									stale={!!yieldError || !!fleetError} on:attention={showNeedsYou} on:output={() => reveal('strategy-output')}
									on:research={() => reveal('mainnet-research')} />
							</AgentNetwork>
						</div>
						<div class="output">
							<ResearchOutput {fleet} produced={yieldData} loading={yieldLoading} error={yieldError}
								on:runs={() => go('tasks')} on:yield={() => reveal('strategy-output')} />
						</div>
						<div class="activity">
							<ActivityFeed {fleet} {activity} {now} loading={activityLoading} error={activityError} on:all={() => go('tasks')} />
						</div>
					{:else if fleetLoading}
						<div class="placeholder" role="status">Loading agent network…</div>
					{/if}
					<div class="mission-panel" class:solo={!fleet}>
						<ActiveMissions bind:this={activeMissions} mainnet={research} {now}
							on:count={event => missionCount = event.detail}
							on:capability={event => canDraft = event.detail}
							on:all={() => go('missions')} on:open={event => go('missions', event.detail)}
							on:mainnet={() => reveal('mainnet-research')} />
					</div>
				</div>
				<MainnetResearch bind:this={mainnet} on:status={event => research = event.detail} />
				<div class="details">
					<div id="strategy-output" tabindex="-1">
						<YieldPanel summaries={yieldSummaries} {names} loading={yieldLoading} error={yieldError} windowLabel={windowKey === '7d' ? '7 days' : '24 hours'} />
					</div>
					<div id="agent-alerts" tabindex="-1">
						<NeedsYouPanel items={attention} loading={fleetLoading} error={fleetError ?? providersError} busy={attentionBusy} on:action={onAttention} />
					</div>
				</div>
			</div>
		{:else if activeTab === 'missions'}
			<MissionsView bind:this={missions} {missionId} let:canCreate let:hasHistory>
				<MissionControl bind:this={missionControl} {now} {fleet} {activity} produced={yieldData}
					{activityError} {fleetError} {yieldError} loading={fleetLoading || yieldLoading || activityLoading}
					{canCreate} {hasHistory} />
			</MissionsView>
		{:else if activeTab === 'discoveries'}
			{#if paper}
				{#key $page.url.search}
					<PaperPortfolioView bind:this={paperView} query={$page.url.searchParams} />
				{/key}
			{:else}
				<div class="grid min-w-0 gap-4">
					<BrainMissionsPanel {now} {names} initialTab="memory" />
					<DiscoveriesView bind:this={discoveries} {missionId} findingId={$page.url.searchParams.get('finding')}
						savedThrough={$page.url.searchParams.get('savedThrough')} {setSavedThrough} />
				</div>
			{/if}
		{:else if activeTab === 'tasks'}
			<RunsView bind:this={runs} {fleet} {now} on:changed={() => void refreshLive()} />
		{:else if activeTab === 'schedules'}
			<SchedulesView {jobs} {now} loading={jobsLoading} error={jobsError} onSave={saveJob} />
		{:else}
			<div class="grid min-w-0 gap-4">
				<nav class="setup-nav" aria-label="Setup sections">
					<div>
						{#each SETUP as item (item.id)}
							<button type="button" title={item.help} aria-current={activeTab === item.id ? 'page' : undefined}
								on:click={() => go(item.id)}>{item.label}</button>
						{/each}
					</div>
					<div>
						<a href="/settings">App settings ↗</a>
						<a href="/agents/toolsets">Toolsets ↗</a>
						<a href="/integrations/mcp">MCP servers ↗</a>
					</div>
				</nav>
				<div class="min-w-0">
					{#if activeTab === 'routing'}
						<SetupAgentModels health={providers?.runtime ?? []} onDirtyChange={(dirty) => (routingDirty = dirty)} onNavigate={(section) => go(section)} />
					{:else if activeTab === 'providers'}
						<SetupProviders health={providers?.runtime ?? []} warnings={providers?.warnings ?? []} onHealthChanged={() => void loadProviders()} />
					{:else if activeTab === 'models'}
						<SetupShortlist onDirtyChange={(dirty) => (modelsDirty = dirty)} />
					{/if}
				</div>
			</div>
		{/if}
	</div>
</div>

<dialog bind:this={infoDialog} class="agents-popup" aria-labelledby="info-title">
	<div class="flex items-center justify-between gap-3">
		<h2 id="info-title" class="flex items-center gap-2.5">
			{#if info === 'reviewer'}<AgentAvatar id="@skeptic" size={32} />Skeptic{:else}{modeLabel}{/if}
		</h2>
		<button class="icon-btn" type="button" aria-label="Close" on:click={() => infoDialog.close()}><AgentIcon name="close" /></button>
	</div>
	{#if info === 'reviewer'}
		<p>The independent reviewer checks the evidence supplied for each experiment. It can flag objections and cannot edit the test or place orders.</p>
		{@const counts = fleet?.run_counts?.['@skeptic']}
		{#if counts}
			<div class="readout">
				<strong>Mission reviews</strong>
				<span>{counts.running} running · {counts.blocked} blocked · {counts.failed} failed</span>
			</div>
		{/if}
		{#if research?.automation}
			<button type="button" class="readout" on:click={() => reveal('mainnet-research')}>
				<strong>Strategy discovery · {research.automation.model}</strong>
				<span>{research.automation.detail}</span>
			</button>
		{/if}
		<a class="terminal-button" href="/agents?tab=tasks&agent=%40skeptic" on:click={() => infoDialog.close()}>View review runs</a>
	{:else}
		{#if autonomy === 'auto' || autonomy === 'semi_auto' || autonomy === 'manual'}
			<p>{systemModeDescription(autonomy)}</p>
		{/if}
		<div class="readout">
			<strong>Agent permissions</strong>
			<span>Research agents can study evidence and propose candidates. Order execution stays with the trading engine and separately configured bots.</span>
			{#if research}
				<span>Mainnet investigation · {research.active && research.investigating ? 'On' : 'Off'}</span>
				<span>Strategy discovery · {research.automation?.enabled ? (research.active ? 'On' : 'Suspended') : 'Off'}</span>
			{/if}
		</div>
		<p>Use the top bar to change the system mode.</p>
		{#if research}<button type="button" class="terminal-button" on:click={() => reveal('mainnet-research')}>View research controls</button>{/if}
	{/if}
</dialog>

{#if drawerAgent}
	{#key drawerAgent.id}
		<AgentDrawer
			agent={drawerAgent}
			attention={drawerAttention}
			{attentionBusy}
			toggleBusy={toggleBusy === drawerAgent.id}
			window={windowKey}
			{now}
			{autonomy}
			failover={$failoverContext}
			on:close={closeAgent}
			on:toggle={(event) => askToggle(event.detail)}
			on:action={onAttention}
			on:changed={() => void refreshLive()}
		/>
	{/key}
{/if}

{#if confirmSpec}
	<DeskConfirmDialog spec={confirmSpec} busy={confirmBusy} on:cancel={() => (confirmSpec = null)} on:confirm={runConfirm} />
{/if}

{#if leaveUrl}
	<DeskConfirmDialog
		spec={{ title: 'Discard unsaved changes?', warn: 'You have unsaved changes on this tab. Leaving the page discards them.', rows: [], cta: 'Discard and leave', danger: true, run: async () => confirmLeave() }}
		on:cancel={() => (leaveUrl = null)}
		on:confirm={confirmLeave}
	/>
{/if}

<style>
	.setup-nav, .setup-nav div { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; }
	.setup-nav { justify-content: space-between; gap: 10px; color: #a4b5cc; font-size: 13px; }
	.setup-nav div:first-child { padding: 4px; border: 1px solid #253146; border-radius: 11px; background: #0c1420; }
	.setup-nav button, .setup-nav a { padding: 7px 12px; border-radius: 7px; }
	.setup-nav button:hover, .setup-nav a:hover { color: #e9f1fe; }
	.setup-nav button[aria-current] { color: #e9f1fe; background: #20304a; }
	@media (max-width: 570px) {
		.setup-nav button, .setup-nav a { padding: 6px; font-size: 12px; }
	}

	.agents-shell {
		container: dashboard / inline-size;
		max-width: 1536px;
		margin: 0 auto;
		padding: clamp(12px, 1.65vw, 26px);
		color: #e9f1fe;
		font-variant-numeric: tabular-nums;
	}
	.workspace-header { margin-bottom: 18px; }
	h1 { margin: 0; font-size: 24px; font-weight: 600; line-height: 1.3; letter-spacing: -.65px; }
	.sync-mobile { display: none; }
	.sync, .sync-mobile, .scope { font-size: 12px; color: #96a8bf; }
	.scope { border: 1px solid #28364a; border-radius: 6px; padding: 3px 7px; }
	.actions, .mode, .primary, .icon-btn, .navigation, .navigation nav, .navigation button, .period {
		display: flex; align-items: center; justify-content: center; gap: 8px;
	}
	.actions { flex-wrap: wrap; }
	.actions :is(button, a), .navigation button, .icon-btn { transition: color .18s, background .18s, border-color .18s; }
	.mode { color: #bfcee2; font-size: 13px; font-weight: 500; padding: 6px 8px; }
	.mode i { width: 6px; height: 6px; border-radius: 50%; background: #98b8e2; }
	.mode i.automatic { background: #56dfbe; box-shadow: 0 0 0 4px #47e3bf12, 0 0 9px #45e9ac52; }
	.mode:hover { color: white; }
	.icon-btn, .primary { min-height: 35px; border-radius: 9px; font-size: 13px; }
	.icon-btn, :global(.agents-popup .icon-btn) {
		display: grid; place-items: center; width: 35px; height: 35px; border: 1px solid #29364a;
		background: #111a28; color: #b6c6de; border-radius: 9px;
	}
	.icon-btn:hover, :global(.agents-popup .icon-btn:hover), .icon-btn.selected { background: #20314a; color: white; }
	.primary { padding: 0 13px; gap: 6px; background: #92c5ff; color: #07182c; border: 1px solid #acd2ff; font-weight: 600; }
	.primary:hover { background: #b4d8ff; }
	.navigation { margin-top: 13px; justify-content: space-between; border-bottom: 1px solid #253146; }
	.navigation nav { gap: clamp(14px, 2vw, 30px); justify-content: start; overflow-x: auto; scrollbar-width: thin; }
	.navigation nav button {
		color: #a4b4c9; font-size: 14px; font-weight: 500; padding: 10px 0 12px;
		border-bottom: 2px solid transparent; white-space: nowrap; gap: 7px;
	}
	.navigation nav button:hover, .period button:hover { color: white; }
	.navigation nav button[aria-current="page"] { border-color: #8dbfff; color: #8dbfff; }
	.navigation nav span { font-size: 11px; padding: 0 5px; border-radius: 5px; line-height: 17px; background: #839fc522; }
	.period { border: 1px solid #263247; border-radius: 8px; background: #080e18; padding: 3px; gap: 2px; margin-bottom: 7px; }
	.period button { padding: 3px 10px; color: #a7b8cc; border-radius: 5px; font-size: 12px; font-weight: 500; }
	.period button[aria-pressed="true"] { color: #ecf5ff; background: #21314a; }
	.overview, .dashboard-grid, .details { display: grid; gap: 18px; min-width: 0; grid-template-columns: minmax(0,1fr); }
	.dashboard-grid { grid-template: "map activity" auto "missions output" auto / minmax(0,1fr) minmax(320px,29%); }
	.dashboard-grid > div, .details > div { min-width: 0; }
	.network { grid-area: map; }
	.output { grid-area: output; }
	.activity { grid-area: activity; }
	.mission-panel { grid-area: missions; }
	.mission-panel :global(.work) { height: 100%; }
	.mission-panel.solo, .placeholder { grid-column: 1 / -1; }
	.placeholder { display: grid; place-items: center; min-height: 320px; background: #101723; border-radius: 14px; color: #96a8bf; }
	.details { grid-template-columns: minmax(0,1.4fr) minmax(0,1fr); }
	.details :global(article), .overview :global(#mainnet-research) {
		background: linear-gradient(125deg,#111a28,#0e1521); border: 1px solid #253146; border-radius: 14px;
	}
	.details :global(article) { max-height: 420px; height: 100%; }
	.details :global(article > header) { padding: 14px 16px; }
	.details :global(h2), .overview :global(#mainnet-research h2) { font-size: 15px; font-weight: 600; }
	:global(.agents-popup) {
		background: #101927; color: #e9f1fe; border: 1px solid #314058; width: min(470px, 94%);
		max-height: 88dvh; overflow-y: auto; margin: auto; padding: 22px; border-radius: 18px; box-shadow: 0 12px 72px #0009;
	}
	:global(.agents-popup[open]) { display: grid; gap: 16px; }
	:global(.agents-popup::backdrop) { background: #030812ac; backdrop-filter: blur(4px); }
	:global(.agents-popup h2) { font-size: 18px; font-weight: 600; letter-spacing: -.35px; }
	:global(.agents-popup p), :global(.agents-popup .readout) { color: #b6c6db; font-size: 13px; line-height: 1.6; }
	:global(.agents-popup .readout) { display: grid; gap: 5px; text-align: left; background: #0b1320; border: 1px solid #253146; border-radius: 11px; padding: 14px; }
	:global(.agents-popup .readout strong) { color: #e9f1fe; font-weight: 600; }
	:global(.agents-popup button.readout:hover) { border-color: #8dbfff; }
	@container dashboard (max-width: 1049px) {
		.overview, .dashboard-grid, .details { gap: 14px; }
		.dashboard-grid { grid-template: "map map" auto "output output" auto "missions activity" auto / minmax(0,1.45fr) minmax(0,1fr); }
		.navigation nav button { font-size: 13px; }
	}
	@container dashboard (max-width: 740px) {
		.navigation nav button :global(svg), .sync { display: none; }
	}
	@container dashboard (max-width: 680px) {
		.dashboard-grid { grid-template: "map" auto "output" auto "missions" auto "activity" auto / minmax(0,1fr); }
		.details { grid-template-columns: minmax(0,1fr); }
		.scope { font-size: 11px; }
		.navigation nav { gap: 13px; }
		.navigation nav button { font-size: 12px; gap: 4px; }
	}
	@container dashboard (max-width: 515px) {
		.workspace-header { margin-bottom: 12px; }
		h1 { font-size: 20px; }
		.actions { gap: 5px; }
		.mode { font-size: 12px; padding: 5px 3px; }
		.icon-btn, .primary { min-height: 32px; height: 32px; font-size: 12px; }
		.icon-btn { width: 31px; }
		.primary { padding: 0 8px; }
		.navigation { flex-wrap: wrap; margin-top: 8px; }
		.navigation nav { width: 100%; justify-content: space-between; gap: 8px; }
		.navigation nav button { padding: 8px 0; }
		.navigation nav span { display: none; }
		.timeframe { width: 100%; display: flex; justify-content: space-between; align-items: baseline; }
		.sync-mobile { display: block; }
	}
	@container dashboard (max-width: 359px) {
		.actions { width: 100%; justify-content: flex-end; }
		.mode { margin-right: auto; }
		.navigation nav button { font-size: 11.5px; }
	}
</style>
