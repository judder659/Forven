<script lang="ts">
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { localReturnPath, taskDisplayId } from '$lib/utils/navigationLinks';
	import { accessDenied, missionHref, missionOwned, runStatusLabel } from '$lib/components/agents/missions/display';
	import { createPoller } from '$lib/utils/polling';
	import { onDestroy, tick } from 'svelte';
	import AgentAvatar from '$lib/components/agents/AgentAvatar.svelte';
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import TaskOverview from '$lib/components/tasks/TaskOverview.svelte';
	import TaskTrace from '$lib/components/tasks/TaskTrace.svelte';
	import TaskData from '$lib/components/tasks/TaskData.svelte';
	import { agentLabel } from '$lib/components/tasks/taskSummary';
	import { typeLabel } from '$lib/utils/agentsHub/agents';
	import {
		getTaskAudit,
		type TaskContainer,
		type TaskAuditEvent,
		type TaskTranscriptMessage,
	} from '$lib/api';
	import type { PageData } from './$types';

	export let data: PageData;

	let task: TaskContainer | null = data.task;
	let auditLog: TaskAuditEvent[] = data.auditLog;
	let toolCalls: Array<Record<string, unknown>> = data.toolCalls;
	let transcript: TaskTranscriptMessage[] = data.transcript;
	let loading = false;
	let nowTick = Date.now();
	let error: string | null = data.loadError;

	const TABS = [
		{ id: 'overview', label: 'Overview' },
		{ id: 'transcript', label: 'Transcript' },
		{ id: 'audit', label: 'Audit Log' },
		{ id: 'tools', label: 'Tool Calls' },
		{ id: 'data', label: 'Run Data' },
		{ id: 'raw', label: 'Raw JSON' },
	] as const;
	let activeTab = 'overview';
	let toolIndex: number | null = null;
	let top: HTMLElement;

	async function navigate(tab: string, index?: number) {
		toolIndex = index ?? null;
		activeTab = tab;
		await tick();
		if (index === undefined) top?.scrollIntoView?.({ block: 'start' });
	}

	$: taskId = $page.params.id ?? '';
	$: taskAgent = task?.agent_id === '@skeptic' || task?.type === 'review_experiment' ? '@skeptic' : task?.agent_id || '';
	$: returnTo = localReturnPath($page.url.searchParams.get('returnTo'), $page.url, '/agents?tab=tasks');

	// Re-sync local state when the load function reruns (e.g. navigating between
	// task ids, where SvelteKit reuses this component instance).
	let lastData: PageData | null = null;
	let refreshRevision = 0;
	let refreshing = false;
	let stale = false;
	$: if (data !== lastData) {
		if (data.taskId !== lastData?.taskId) {
			activeTab = 'overview';
			toolIndex = null;
			nowTick = Date.now();
		}
		lastData = data;
		refreshRevision += 1;
		refreshing = false;
		stale = false;
		task = data.task;
		auditLog = data.auditLog;
		toolCalls = data.toolCalls;
		transcript = data.transcript;
		error = data.loadError;
		loading = false;
	}

	function taskStatus(t: TaskContainer): string {
		return runStatusLabel(String(t?.status || 'pending').toLowerCase());
	}

	async function loadTask(silent = false) {
		// Silent refreshes (auto-poll) update data in place without flashing the
		// full-page loading/error state, so live tasks refresh unobtrusively.
		if (refreshing) return;
		const request = ++refreshRevision;
		refreshing = true;
		if (!silent) {
			loading = !task;
			error = null;
		}
		try {
			const details = await getTaskAudit(taskId);
			if (request !== refreshRevision) return;
			stale = false;
			task = details.task;
			auditLog = Array.isArray(details.audit_log) ? details.audit_log : [];
			toolCalls = Array.isArray(details.tool_calls) ? details.tool_calls : [];
			transcript = Array.isArray(details.transcript) ? details.transcript : [];
		} catch (e) {
			if (request !== refreshRevision) return;
			if (accessDenied(e)) {
				task = null;
				auditLog = [];
				toolCalls = [];
				transcript = [];
				error = 'Sign in to view this run.';
			} else if (task) {
				stale = true;
			} else {
				error = 'Could not load task details.';
			}
		} finally {
			if (request === refreshRevision) {
				refreshing = false;
				loading = false;
			}
		}
	}

	// Queued and parked mission tasks can change after the parent mission closes.
	const REFRESH_INTERVAL_MS = 7000;
	const refreshTimer = createPoller(() => {
		if (!loading) return loadTask(true);
	}, REFRESH_INTERVAL_MS, false);
	let tickTimer: ReturnType<typeof setInterval> | null = null;

	function syncLiveTimers(row: TaskContainer | null) {
		const running = row && taskStatus(row) === 'running';
		const waiting = row && (
			['pending', 'paused_manual', 'mission_pending', 'mission_paused'].includes(row.status) ||
			(missionOwned(row) && (
				(row.status === 'blocked' && row.mission_terminal === false) ||
				(row.mission_id && Array.isArray(row.pending_call_ids) && row.pending_call_ids.length > 0)
			))
		);
		if (running || waiting) {
			if (!refreshTimer.running) refreshTimer.start();
		} else {
			refreshTimer.stop();
		}
		if (running && !tickTimer) {
			tickTimer = setInterval(() => { nowTick = Date.now(); }, 1000);
		} else if (!running && tickTimer) {
			clearInterval(tickTimer);
			tickTimer = null;
		}
	}

	$: syncLiveTimers(task);

	function goBack() {
		void goto(returnTo);
	}

	onDestroy(() => {
		refreshRevision += 1;
		syncLiveTimers(null);
	});
</script>

<svelte:head><title>{task?.display_id || taskId} · Task details | Forven</title></svelte:head>

<div class="task-page" data-testid="task-page">
	<header bind:this={top}>
		<div class="toolbar">
			<button class="action" type="button" on:click={goBack}>← Back</button>
			{#if task}
				<h1>{task.display_id || taskDisplayId(task.id)}</h1>
				<span class="status" data-status={taskStatus(task)}>{taskStatus(task)}</span>
				{#if missionOwned(task)}
					<a href={missionHref(task.mission_id)}>Open mission</a>
				{/if}
			{/if}
			<button class="action refresh" type="button" disabled={refreshing} aria-label="Refresh" title="Refresh task" on:click={() => loadTask()}>
				<AgentIcon name="refresh" /><span>Refresh</span>
			</button>
		</div>
		{#if task}
			<div class="title">
				<AgentAvatar id={taskAgent} size={48} />
				<div class="min-w-0">
					<h2>{task.title || typeLabel(task.type)}</h2>
					<div class="byline">
						{#if taskAgent && taskAgent !== '@skeptic'}
							<a title={taskAgent} href={'/agents?agent=' + encodeURIComponent(taskAgent)}>{agentLabel(taskAgent)}</a>
						{:else}
							<span>{agentLabel(taskAgent)}</span>
						{/if}
						{#if task.type}<span>·</span><span class="capitalize">{typeLabel(task.type)}</span>{/if}
						{#if taskStatus(task) === 'running' && !stale}<span>·</span><span>Updates every 7s</span>{/if}
					</div>
				</div>
			</div>
		{/if}
	</header>
	{#if task}
		<nav aria-label="Task sections">
			{#each TABS as tab}
				<button type="button" aria-pressed={activeTab === tab.id} on:click={() => navigate(tab.id)}>
					{tab.label}
					{#if tab.id === 'audit'}<span>{auditLog.length}</span>
					{:else if tab.id === 'tools'}<span>{toolCalls.length}</span>
					{:else if tab.id === 'transcript'}<span>{transcript.length}</span>{/if}
				</button>
			{/each}
		</nav>
	{/if}

	{#if loading}
		<p role="status">Reading task…</p>
	{:else if error}
		<p role="alert">{error}</p>
	{:else if task}
		{#if stale}<p role="status">Refresh failed. Showing the last recorded state.</p>{/if}
		{#key data.taskId}
			{#if activeTab === 'overview'}
				<TaskOverview {task} {auditLog} {toolCalls} {transcript} now={nowTick} {navigate} />
			{:else if activeTab === 'data' || activeTab === 'raw'}
				<TaskData tab={activeTab} {task} {auditLog} {toolCalls} {transcript} />
			{:else}
				<TaskTrace tab={activeTab} {auditLog} {toolCalls} {transcript} initialToolIndex={toolIndex} />
			{/if}
		{/key}
	{/if}
</div>

<style>
	.task-page { width: 100%; max-width: 1360px; min-width: 0; margin: 0 auto; padding: clamp(14px, 2vw, 30px) clamp(12px, 2vw, 28px) 36px; color: #e9f1fe; overflow-wrap: anywhere; font-size: 14px; font-variant-numeric: tabular-nums; }
	header { scroll-margin-top: 24px; }
	.toolbar, .title, .byline, nav, button, .status { display: flex; gap: 10px; align-items: center; }
	.toolbar, .byline { flex-wrap: wrap; }
	.toolbar { font-size: 13px; }
	.action { font-weight: 500; color: #c5d6ee; gap: 7px; border: 1px solid #2c3c54; border-radius: 8px; padding: 7px 11px; background: #111b2a; }
	.action:hover:enabled { background: #1c304b; }
	.action:disabled { opacity: .6; }
	.refresh { margin-left: auto; }
	a { color: #8dbfff; }
	a:hover { text-decoration: underline; }
	h1 { color: #b6c7de; font-size: 14px; font-weight: 500; }
	.status { gap: 6px; color: #b3c4da; font-size: 12px; padding: 3px 9px; border-radius: 7px; background: color-mix(in srgb, currentColor 10%, transparent); text-transform: capitalize; }
	.status::before { content: ''; display: block; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
	.status:is([data-status=running],[data-status=done],[data-status=reviewed],[data-status=completed]) { color: #5cdebe; }
	.status:is([data-status=blocked],[data-status=paused]) { color: #ffbd79; }
	.status:is([data-status=failed],[data-status=error],[data-status=rejected]) { color: #ff9da5; }
	.title { margin: 22px 0 14px; gap: 14px; }
	h2 { font-size: clamp(19px, 2vw, 25px); font-weight: 600; line-height: 1.27; letter-spacing: -.025em; }
	.byline { margin-top: 5px; font-size: 13px; color: #a4b5cc; gap: 5px 9px; }
	nav { position: sticky; top: 0; z-index: 2; background: #0b111b; margin-bottom: 18px; border-bottom: 1px solid #253146; gap: clamp(14px, 2.1vw, 28px); }
	nav button { gap: 6px; font-size: 14px; padding: 11px 0; color: #a4b5cc; border-bottom: 2px solid transparent; font-weight: 500; }
	nav button:hover { color: #e9f1fe; }
	nav button[aria-pressed=true] { color: #8dbfff; border-color: #8dbfff; }
	nav span { font-size: 11px; padding: 1px 6px; background: #1a2637; border-radius: 5px; }
	p[role] { padding: 12px 0; color: #ffcd91; }
	@media (max-width: 740px) {
		nav { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 0 5px; }
		nav button { justify-content: center; font-size: 12px; padding: 9px 0; }
		.title { align-items: flex-start; margin-top: 17px; --agent-avatar-size: 36px; gap: 10px; }
		.byline { font-size: 12px; }
		.toolbar { gap: 6px; }
		.refresh span { display: none; }
	}
	@media (max-width: 420px) {
		nav span { display: none; }
		.action { padding: 6px 8px; }
	}
</style>
