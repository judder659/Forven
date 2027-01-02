<script lang="ts">
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import '$lib/components/ui/workspace.css';
	import { onDestroy, onMount } from 'svelte';
	import {
		getDiagnosticsSnapshot,
		getResumableTasks,
		resumeTask,
		type CheckResult,
		type CheckStatus,
		type DiagnosticsSnapshot,
		type ResumableTask,
	} from '$lib/api/diagnostics';
	import ErrorBanner from '$lib/components/ErrorBanner.svelte';
	import LoadingState from '$lib/components/LoadingState.svelte';
	import NotificationsInbox from '$lib/components/diagnostics/NotificationsInbox.svelte';
	import { setPageContext } from '$lib/stores/pageContext';

	import { resumeWarning } from '$lib/utils/resumableTasks';

	const AUTO_REFRESH_MS = 60_000;

	let snapshot: DiagnosticsSnapshot | null = null;
	let resumable: ResumableTask[] = [];
	let loading = true;
	let error = '';
	let runsError = '';
	let checkingRuns = true;
	let readVersion = 0;
	let actionError = '';
	let actionMessage = '';
	let resumingId: number | null = null;
	let refreshTimer: ReturnType<typeof setInterval> | null = null;
	let lastReadStarted = 0;
	let expanded = new Set<string>();

	$: if (snapshot) {
		const failing = (snapshot.checks ?? []).filter((c) => c.status === 'fail').map((c) => c.name);
		const warning = (snapshot.checks ?? []).filter((c) => c.status === 'warn').map((c) => c.name);
		setPageContext({
			summary: `Runtime checks (${overallTitle(overall)}${failing.length ? `, ${failing.length} failing` : ''}${warning.length ? `, ${warning.length} warning` : ''})`,
			data: {
				overall: overall ?? 'unknown',
				failing_checks: failing,
				warning_checks: warning,
				resumable_tasks: checkingRuns || runsError ? null : resumable.length,
			},
		});
	}

	const STATUS_LABEL: Record<CheckStatus, string> = {
		pass: 'Pass',
		warn: 'Warn',
		fail: 'Fail',
	};

	function statusClasses(status: CheckStatus | undefined): string {
		switch (status) {
			case 'pass':
				return 'text-emerald-400 border-emerald-900 bg-emerald-500/10';
			case 'warn':
				return 'text-yellow-400 border-yellow-900 bg-yellow-500/10';
			case 'fail':
				return 'text-red-400 border-red-900 bg-red-500/10';
			default:
				return 'text-sc-ink2 border-sc-line2 bg-sc-panel2';
		}
	}

	function statusDot(status: CheckStatus): string {
		switch (status) {
			case 'pass':
				return 'bg-emerald-500';
			case 'warn':
				return 'bg-yellow-400';
			case 'fail':
				return 'bg-red-500';
			default:
				return 'bg-sc-line2';
		}
	}

	function overallTitle(status: CheckStatus | undefined): string {
		switch (status) {
			case 'pass':
				return 'All checks passed';
			case 'warn':
				return 'Attention Needed';
			case 'fail':
				return 'Failures Detected';
			default:
				return 'Status Unknown';
		}
	}

	type CostRollup = { cost_usd: number; task_count: number; total_tokens: number; window_hours: number };

	function costRollup(list: CheckResult[]): CostRollup | null {
		const row = list.find((c) => c.name === 'recent_costs');
		if (!row) return null;
		const d = row.detail ?? {};
		if (d.cost_usd == null || d.cost_usd === '' || !Number.isFinite(Number(d.cost_usd))) return null;
		const num = (v: unknown): number => Number(v) || 0;
		return {
			cost_usd: num(d.cost_usd),
			task_count: num(d.task_count),
			total_tokens: num(d.total_tokens),
			window_hours: num(d.window_hours) || 24,
		};
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	function detailEntries(detail: Record<string, unknown>): Array<[string, string]> {
		return Object.entries(detail).map(([key, value]) => [key, formatDetailValue(value)]);
	}

	function formatDetailValue(value: unknown): string {
		if (value === null || value === undefined) return '—';
		if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
			return String(value);
		}
		try {
			return JSON.stringify(value);
		} catch {
			return String(value);
		}
	}

	function toggleExpanded(name: string) {
		const next = new Set(expanded);
		if (next.has(name)) next.delete(name);
		else next.add(name);
		expanded = next;
	}

	async function loadSnapshot(version: number) {
		try {
			const snap = await getDiagnosticsSnapshot();
			if (version !== readVersion) return;
			snapshot = snap;
			error = '';
		} catch (err) {
			if (version !== readVersion) return;
			snapshot = null;
			error = err instanceof Error ? err.message : 'Failed to load diagnostics.';
		} finally {
			if (version === readVersion) loading = false;
		}
	}

	async function loadRuns(version: number) {
		checkingRuns = true;
		try {
			const list = await getResumableTasks();
			if (version !== readVersion) return;
			resumable = list.tasks ?? [];
			runsError = '';
		} catch (err) {
			if (version !== readVersion) return;
			resumable = [];
			runsError = err instanceof Error ? err.message : 'Failed to check resumable runs.';
		} finally {
			if (version === readVersion) checkingRuns = false;
		}
	}

	function loadAll() {
		const version = ++readVersion;
		lastReadStarted = Date.now();
		return Promise.all([loadSnapshot(version), loadRuns(version)]);
	}

	function refreshAfterReconnect() {
		if (!document.hidden && resumingId === null) void loadAll();
	}

	function refreshOnReturn() {
		if (Date.now() - lastReadStarted >= AUTO_REFRESH_MS) refreshAfterReconnect();
	}

	// The button shows progress for a manual run only, so background refreshes
	// don't flicker it.
	let running = false;
	async function runChecksNow() {
		if (running || resumingId !== null) return;
		running = true;
		try {
			await loadAll();
		} finally {
			running = false;
		}
	}

	async function handleResume(task: ResumableTask) {
		if (resumingId !== null || checkingRuns || task.provider_receipt_hold || !resumable.includes(task)) return;
		const warning = resumeWarning(task);
		if (warning && !window.confirm(`${warning} Resume ${task.display_id ?? '#' + task.id} anyway?`)) return;
		resumingId = task.id;
		actionMessage = '';
		actionError = '';
		try {
			await resumeTask(task.id);
			resumable = resumable.filter(row => row.id !== task.id);
			actionMessage = `Task ${task.display_id ?? task.id} re-queued.`;
		} catch (err) {
			actionError = `Resume of ${task.display_id ?? `#${task.id}`} failed: ${
				err instanceof Error ? err.message : 'unknown error'
			}`;
		} finally {
			if (refreshTimer !== null) await loadAll();
			resumingId = null;
		}
	}

	onMount(() => {
		void loadAll();
		refreshTimer = setInterval(() => {
			if (!running && !checkingRuns && !loading) refreshOnReturn();
		}, AUTO_REFRESH_MS);
		window.addEventListener('forven:reconnected', refreshAfterReconnect);
		document.addEventListener('visibilitychange', refreshOnReturn);
		return () => {
			window.removeEventListener('forven:reconnected', refreshAfterReconnect);
			document.removeEventListener('visibilitychange', refreshOnReturn);
		};
	});

	onDestroy(() => {
		readVersion++;
		if (refreshTimer !== null) {
			clearInterval(refreshTimer);
			refreshTimer = null;
		}
	});

	let checkFilter = '';
	$: checks = snapshot?.checks ?? [];
	$: visibleChecks = checks.filter(check => !checkFilter || check.status === checkFilter);
	let runs: HTMLDivElement;
	$: summary = snapshot?.summary ?? { pass: 0, warn: 0, fail: 0 };
	// A snapshot with zero checks is "unknown", not healthy — never imply false-green.
	$: overall = checks.length === 0 ? undefined : snapshot?.overall;
	$: cost = costRollup(checks);
	$: mcpServers = snapshot?.mcp_servers ?? [];
</script>

<svelte:head>
	<title>Diagnostics | Forven</title>
	<meta name="description" content="Health checks, 24h cost rollup, and resumable runs for the Forven runtime." />
</svelte:head>

<div class="work-page work-stack diagnostics" data-testid="diagnostics">
	<header class="work-heading">
		<div class="work-actions">
			<h1>Diagnostics</h1>
			{#if snapshot}<span class="work-sub">Updated {formatTimestamp(snapshot.generated_at)} · every 60s</span>{/if}
		</div>
		<button class="work-button action" type="button" on:click={runChecksNow} disabled={loading || running || resumingId !== null}>
			<AgentIcon name="refresh" />{loading || running ? 'Running…' : 'Run checks now'}
		</button>
	</header>

	{#if error}
		<ErrorBanner message={error} tone="error" />
	{/if}

	{#if actionError}
		<ErrorBanner message={actionError} tone="warning" dismissible on:dismiss={() => (actionError = '')} />
	{/if}

	{#if actionMessage}
		<div class="border border-yellow-900 bg-yellow-500/5 px-4 py-3 text-sm text-yellow-400">
			{actionMessage}
		</div>
	{/if}

	{#if loading && !snapshot}
		<LoadingState message="Running diagnostics…" />
	{/if}

	{#if snapshot}
		<section class="stats work-card" aria-label="Snapshot summary">
			<div>
				<div class="stat-title"><AgentIcon name="tasks" />Runtime checks</div>
				<strong aria-live="polite" class:good={overall === 'pass'} class:warn={overall === 'warn'} class:bad={overall === 'fail'}>{overallTitle(overall)}</strong>
				{#if checks.length}
					<div class="bar" aria-hidden="true">
						{#each ['pass','warn','fail'] as status}
							{@const n = summary[status as CheckStatus]}
							{#if n}<i class={status} style:flex-grow={n}></i>{/if}
						{/each}
					</div>
					{summary.pass} pass · {summary.warn} warn · {summary.fail} fail
				{/if}
				<p>Trading alerts are tracked separately in Notifications.</p>
			</div>
			<div>
				<div class="stat-title"><AgentIcon name="brief" />Cost{#if cost} ({cost.window_hours}h){/if}</div>
				{#if cost}
					<strong>${cost.cost_usd.toFixed(4)}</strong>
					{cost.task_count} {cost.task_count === 1 ? 'task' : 'tasks'} · {cost.total_tokens.toLocaleString()} tokens
				{:else}
					<strong>—</strong>No cost data
				{/if}
			</div>
			<button type="button" on:click={() => { runs.focus({ preventScroll: true }); runs.scrollIntoView({ block: 'start' }); }}>
				<div class="stat-title"><AgentIcon name="refresh" />Resumable Runs <AgentIcon name="chevron" /></div>
				<strong>{runsError || checkingRuns ? '—' : resumable.length}</strong>Review interrupted tasks
			</button>
		</section>
	{/if}

	<!-- Independent of the snapshot: the sidebar badge counts these, so the inbox
	     must render (and be actionable) even if the health checks fail to load. -->
	<NotificationsInbox />

	{#if snapshot}
		<div class="work-card">
			<div class="work-card-heading">
				<h2>Health Checks</h2>
				<div class="work-actions">
					<span class="work-sub">{visibleChecks.length} of {checks.length}</span>
					<select class="work-select" aria-label="Filter health checks" bind:value={checkFilter}>
						<option value="">All checks</option><option value="fail">Failed</option>
						<option value="warn">Warnings</option><option value="pass">Passed</option>
					</select>
				</div>
			</div>
			<div class="divide-y divide-sc-line">
				{#each visibleChecks as check (check.name)}
					{@const isOpen = expanded.has(check.name)}
					{@const details = detailEntries(check.detail ?? {})}
					<div class="px-4 py-3">
						<button
							class="w-full flex items-start justify-between gap-4 text-left"
							on:click={() => toggleExpanded(check.name)}
							aria-expanded={isOpen}
						>
							<div class="flex items-start gap-3 min-w-0">
								<span class="mt-1 inline-block w-2 h-2 rounded-full shrink-0 {statusDot(check.status)}"></span>
								<div class="min-w-0">
									<div class="text-sm font-medium text-sc-ink">{check.name}</div>
									<div class="text-[11px] text-sc-ink2 mt-0.5">{check.summary}</div>
									{#if check.checked_at}
										<div class="text-[10px] text-sc-ink3 mt-0.5">checked {formatTimestamp(check.checked_at)}</div>
									{/if}
								</div>
							</div>
							<span class="font-plex-cond text-[11px] font-medium rounded-md px-2 py-0.5 border shrink-0 {statusClasses(check.status)}">
								{STATUS_LABEL[check.status] ?? check.status}
							</span>
						</button>
						{#if isOpen && details.length > 0}
							<div class="mt-3 ml-5 border-l border-sc-line pl-4 space-y-1">
								{#each details as [key, value]}
									<div class="grid sm:grid-cols-[140px_minmax(0,1fr)] break-words gap-2 text-[11px]">
										<div class="text-sc-ink3 truncate">{key}</div>
										<div class="text-sc-ink2 break-all">{value}</div>
									</div>
								{/each}
							</div>
						{/if}
					</div>
				{/each}
				{#if checks.length === 0}
					<div class="px-4 py-6 text-center text-xs text-sc-ink3">No checks reported.</div>
				{:else if !visibleChecks.length}
					<p class="p-5 work-sub">No matching checks. <button class="underline" on:click={() => checkFilter = ''}>Show all checks</button></p>
				{/if}
			</div>
		</div>

		{#if mcpServers.length > 0}
			<div class="rounded-md border border-sc-line bg-sc-panel">
				<div class="px-4 py-3 border-b border-sc-line flex items-center justify-between">
					<h2 class="text-[14px] font-semibold text-sc-ink2">MCP Servers</h2>
					<span class="text-[10px] text-sc-ink3">Select a server to manage</span>
				</div>
				<div class="divide-y divide-sc-line">
					{#each mcpServers as server (server.name)}
						<a
							href="/integrations/mcp/{encodeURIComponent(server.name)}"
							class="px-4 py-3 flex items-start justify-between gap-4 hover:bg-sc-panel2 transition-colors"
						>
							<div class="flex items-start gap-3 min-w-0">
								<span
									class="mt-1 inline-block w-2 h-2 rounded-full shrink-0 {!server.enabled
										? 'bg-sc-line2'
										: server.last_status === 'ok'
											? 'bg-emerald-500'
											: server.last_status === 'error'
												? 'bg-red-500'
												: 'bg-sc-line2'}"
								></span>
								<div class="min-w-0">
									<div class="text-sm font-medium text-sc-ink">
										{server.name}
										{#if server.transport}
											<span class="text-[10px] font-normal text-sc-ink3">· {server.transport}</span>
										{/if}
										{#if !server.enabled}
											<span class="text-[10px] font-normal text-sc-ink3">· disabled</span>
										{/if}
									</div>
									<div class="text-[11px] text-sc-ink2 mt-0.5">
										{server.last_status ?? 'never checked'}
										{#if server.last_status_at}
											· {formatTimestamp(server.last_status_at)}
										{/if}
									</div>
									{#if server.last_error_short}
										<div class="text-[11px] text-red-400 mt-1 break-all">{server.last_error_short}</div>
									{/if}
								</div>
							</div>
							<span class="text-[10px] text-sc-ink3 shrink-0 mt-1">→</span>
						</a>
					{/each}
				</div>
			</div>
		{/if}

	{/if}

	<div bind:this={runs} class="work-card scroll-mt-4" tabindex="-1">
		<div class="px-4 py-3 border-b border-sc-line flex items-center justify-between">
			<h2 class="text-[14px] font-semibold text-sc-ink2">Resumable Runs</h2>
			<span class="text-[10px] text-sc-ink3">{#if !runsError && !checkingRuns}{resumable.length} waiting{/if}</span>
		</div>
		{#if runsError}
			<ErrorBanner message={runsError} tone="warning" />
		{:else if checkingRuns && !resumable.length}
			<LoadingState message="Checking interrupted runs…" />
		{:else if resumable.length === 0}
			<div class="px-4 py-6 text-center text-xs text-sc-ink3">
				No interrupted runs. Runs left going when the app closes show up here.
			</div>
		{:else}
			<div class="divide-y divide-sc-line">
				{#each resumable as task (task.id)}
					{@const warning = resumeWarning(task)}
					<div class="px-4 py-3 flex flex-wrap items-center justify-between gap-4">
						<div class="min-w-0">
							<div class="text-sm font-medium text-sc-ink flex items-center gap-2">
								<span class="truncate">{task.display_id ?? `#${task.id}`} · {task.title}</span>
								{#if task.type}
									<span
										class="text-[10px] font-normal uppercase tracking-wider px-1.5 py-0.5 border shrink-0 {warning
											? 'text-yellow-400 border-yellow-900 bg-yellow-500/10'
											: 'text-sc-ink2 border-sc-line2 bg-sc-panel2'}"
									>
										{task.type}
									</span>
								{/if}
							</div>
							<div class="text-[11px] text-sc-ink3 mt-0.5">
								Agent {task.agent_id ?? 'unknown'} · interrupted {formatTimestamp(task.interrupted_at)}
								{#if task.started_at}
									· started {formatTimestamp(task.started_at)}
								{/if}
								{#if task.checkpoint_count > 0}
									· {task.checkpoint_count} checkpoint(s)
								{/if}
							</div>
							{#if task.latest_checkpoint}
								<div class="text-[11px] text-sc-ink2 mt-1 truncate">
									latest: {task.latest_checkpoint.key} ({formatTimestamp(task.latest_checkpoint.updated_at)})
								</div>
							{/if}
							{#if warning}
								<div class="text-[11px] text-yellow-400 mt-1">
									{warning}
								</div>
							{/if}
						</div>
						{#if !task.provider_receipt_hold}
							<button
								class="rounded-md text-[12px] border px-3 py-1.5 transition-colors disabled:opacity-60 {warning
									? 'border-yellow-800 text-yellow-300 hover:bg-yellow-500/10'
									: 'border-sc-line2 text-sc-ink2 hover:border-sc-line2 hover:text-sc-ink'}"
								on:click={() => handleResume(task)}
								disabled={resumingId !== null || checkingRuns}
							>
								{resumingId === task.id ? 'Resuming…' : warning ? 'Resume (caution)' : 'Resume'}
							</button>
						{/if}
					</div>
				{/each}
			</div>
		{/if}
	</div>
</div>

<style>
	.stats { display: grid; grid-template-columns: minmax(0,1.5fr) repeat(2,minmax(0,1fr)); overflow: hidden; }
	.stats > * { padding: 18px 22px; font-size: 13px; color: #a4b5cc; text-align: left; }
	.stats > * + * { border-left: 1px solid #253146; }
	.stats > div:first-child { background: linear-gradient(115deg,#152539,#101824); }
	.stats button { align-self: stretch; display: flex; flex-direction: column; align-items: flex-start; }
	.stats button:hover { background: #172438; }
	.stat-title { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 500; color: #e4edfc; }
	.stat-title :global(svg) { color: #8dbfff; }
	strong { display: block; margin: 8px 0; font-size: 22px; font-weight: 600; letter-spacing: -.4px; color: #e9f1fe; }
	.stats p { font-size: 12px; margin-top: 5px; }
	.good { color: #59dabc; }
	.warn { color: #efbc77; }
	.bad { color: #ff94a1; }
	.bar { display: flex; width: 100%; gap: 2px; height: 6px; border-radius: 4px; overflow: hidden; margin-bottom: 7px; }
	.pass { background: #59dabc; }
	i.warn { background: #efbc77; }
	.fail { background: #ff94a1; }
	.diagnostics :global(.work-card-heading select) { min-height: 32px; padding: 4px 9px; }
	@media (max-width: 960px) {
		.stats { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.stats > div:first-child { grid-column: 1/-1; border-bottom: 1px solid #253146; }
		.stats > * { padding: 14px; }
		.stats > div:nth-child(2) { border-left: none; }
	}
	@media (max-width: 430px) {
		.stats > * { padding: 12px; font-size: 12px; }
		.stat-title { font-size: 13px; }
		.stat-title :global(svg) { display: none; }
		strong { font-size: 18px; }
	}
</style>
