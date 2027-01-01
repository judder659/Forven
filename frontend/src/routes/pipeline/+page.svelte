<script lang="ts">
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import '$lib/components/ui/workspace.css';
	import { onMount, onDestroy } from 'svelte';
	import {
		getJobs,
		getDashboardOverview,
		type Job,
		type DashboardOverview,
		type Scan,
	} from '$lib/api';
	import { activeProcesses, type TrackedProcess } from '$lib/stores/processTracker';
	import { createRealtimeRefresh } from '$lib/utils/realtime';
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { getCodeReviewLog, type CodeReviewLogEntry } from '$lib/api/lifecycle';
	import { ApiError } from '$lib/api/core';
	import { parseUtc } from '$lib/utils/forge/time';
	import LiveEngineReview from '$lib/components/lifecycle/LiveEngineReview.svelte';
	import PaperRevalidationQueue from '$lib/components/lifecycle/PaperRevalidationQueue.svelte';
	import PipelineQueue from '$lib/components/lifecycle/PipelineQueue.svelte';
	import PipelineExplainBoard from '$lib/components/lifecycle/PipelineExplainBoard.svelte';

	type PipelineTab = 'strategies' | 'pipeline' | 'code-review';
	const ACTIVE_LIMIT = 20;

	let runningUnavailable = true;
	let historyUnavailable = true;
	let runningCapped = false;
	let accessLost = false;
	let syncedAt = '';
	let refreshing = false;
	let recentJobs: Job[] = [];
	let runningJobs: Job[] = [];
	let overview: DashboardOverview | null = null;
	let loading = true;
	let error: string | null = null;

	let activeTab: PipelineTab = 'strategies';
	$: {
		const requested = $page.url.searchParams.get('tab');
		activeTab = requested === 'pipeline' || requested === 'code-review' ? requested : 'strategies';
	}
	let mounted = false;
	let codeReviewLog: CodeReviewLogEntry[] = [];
	let codeReviewLoading = false;
	let codeReviewError: string | null = null;
	let codeReviewVersion = 0;
	let refreshVersion = 0;

	function selectTab(tab: PipelineTab) {
		const url = new URL($page.url);
		url.searchParams.set('tab', tab);
		goto(url.pathname + url.search, { replaceState: true, keepFocus: true, noScroll: true });
	}

	async function loadCodeReviewLog() {
		if (codeReviewLoading) return;
		const request = ++codeReviewVersion;
		codeReviewLoading = true;
		try {
			const log = await getCodeReviewLog();
			if (request !== codeReviewVersion) return;
			codeReviewLog = log;
			codeReviewError = null;
		} catch (e) {
			if (request !== codeReviewVersion) return;
			codeReviewLog = [];
			codeReviewError = e instanceof Error ? e.message : 'Failed to load code review log';
		} finally {
			if (request === codeReviewVersion) codeReviewLoading = false;
		}
	}

	async function refresh() {
		if (refreshing || activeTab !== 'pipeline') return;
		const request = ++refreshVersion;
		refreshing = true;
		try {
			const [succeeded, failed, running, queued, dash] = await Promise.allSettled([
				getJobs('succeeded', 10),
				getJobs('failed', 10),
				getJobs('running', ACTIVE_LIMIT),
				getJobs('queued', ACTIVE_LIMIT),
				getDashboardOverview(),
			]);
			if (request !== refreshVersion) return;
			const jobReads = [succeeded, failed, running, queued];
			accessLost = [...jobReads, dash].some(result =>
				result.status === 'rejected' && result.reason instanceof ApiError && [401, 403].includes(result.reason.status)
			);
			if (accessLost) {
				runningUnavailable = historyUnavailable = true;
				recentJobs = runningJobs = [];
				overview = null;
				syncedAt = '';
				error = 'Sign in to view current processes.';
				return;
			}

			runningUnavailable = running.status !== 'fulfilled' || queued.status !== 'fulfilled';
			historyUnavailable = succeeded.status !== 'fulfilled' || failed.status !== 'fulfilled';
			// A job can move between buckets while reads settle. Use the latest
			// status, preferring completion and running at equal timestamps.
			const jobs = new Map<string, Job>();
			for (const result of jobReads) {
				if (result.status !== 'fulfilled') continue;
				for (const job of result.value) {
					const prior = jobs.get(job.id);
					if (!prior || jobTime(job) > jobTime(prior)) jobs.set(job.id, job);
				}
			}
			const latest = [...jobs.values()];
			if (!historyUnavailable) recentJobs = latest.filter(job => job.status === 'succeeded' || job.status === 'failed')
				.sort((a, b) => jobTime(b) - jobTime(a)).slice(0, 20);
			if (running.status === 'fulfilled' && queued.status === 'fulfilled') {
				runningJobs = latest.filter(job => job.status === 'running' || job.status === 'queued');
				runningCapped = running.value.length >= ACTIVE_LIMIT || queued.value.length >= ACTIVE_LIMIT;
			}
			overview = dash.status === 'fulfilled' ? dash.value : null;
			const missing = [runningUnavailable && 'active processes', historyUnavailable && 'recent completions', dash.status === 'rejected' && 'autopilot'].filter(Boolean);
			error = missing.length ? 'Unavailable: ' + missing.join(', ') + (syncedAt ? '. Last full update ' + syncedAt : '') : null;
			if (!error) syncedAt = new Date().toLocaleTimeString();
		} catch (e) {
			if (request === refreshVersion) error = e instanceof Error ? e.message : 'Failed to load pipeline data';
		} finally {
			if (request === refreshVersion) {
				loading = false;
				refreshing = false;
			}
		}
	}

	function jobTime(job: Job): number {
		return parseUtc(job.updated_at ?? job.created_at) ?? 0;
	}

	const realtimeController = createRealtimeRefresh(refresh, {
		seeded: true, fallbackMs: 15_000,
		pollWhenWsOfflineOnly: false,
	});

	// Subscribe and fetch only the visible section. Opening Strategies should
	// not also run four job queries and a dashboard refresh.
	$: if (mounted) {
		if (activeTab === 'pipeline') {
			void refresh();
			realtimeController.start();
		} else {
			refreshVersion++;
			refreshing = false;
			realtimeController.stop();
		}
		if (activeTab === 'code-review') void loadCodeReviewLog();
		else {
			codeReviewVersion++;
			codeReviewLoading = false;
		}
	}
	onMount(() => { mounted = true; });

	onDestroy(() => {
		refreshVersion++;
		codeReviewVersion++;
		realtimeController.stop();
	});

	function timeAgo(dateStr: string | null | undefined): string {
		if (!dateStr) return '-';
		const parsed = parseUtc(dateStr);
		if (parsed === null) return '-';
		const ms = Date.now() - parsed;
		if (ms < 0) return 'now';
		const seconds = Math.floor(ms / 1000);
		if (seconds < 60) return `${seconds}s ago`;
		const minutes = Math.floor(seconds / 60);
		if (minutes < 60) return `${minutes}m ago`;
		const hours = Math.floor(minutes / 60);
		if (hours < 24) return `${hours}h ago`;
		const days = Math.floor(hours / 24);
		return `${days}d ago`;
	}

	function elapsed(addedAt: number): string {
		const ms = Date.now() - addedAt;
		const seconds = Math.floor(ms / 1000);
		if (seconds < 60) return `${seconds}s`;
		const minutes = Math.floor(seconds / 60);
		if (minutes < 60) return `${minutes}m`;
		const hours = Math.floor(minutes / 60);
		return `${hours}h ${minutes % 60}m`;
	}

	function progressPercent(proc: TrackedProcess): number | null {
		if (proc.type === 'job') {
			const job = proc.data as Job;
			if (!job.progress) return null;
			const match = String(job.progress).match(/(\d+)/);
			return match ? Math.min(100, parseInt(match[1])) : null;
		}
		if (proc.type === 'scan') {
			const scan = proc.data as Scan;
			if (scan.progress_json?.pct_complete != null) return Math.round(scan.progress_json.pct_complete);
			if (scan.total_combinations > 0 && scan.completed_count >= 0) {
				return Math.round((scan.completed_count / scan.total_combinations) * 100);
			}
			return null;
		}
		return null;
	}

	function typeBadgeClass(type: string): string {
		switch (type) {
			case 'job': return 'bg-sc-panel2 text-sc-ink border-sc-line2';
			case 'scan': return 'bg-sc-panel2 text-sc-ink2 border-sc-line2';
			case 'tournament': return 'bg-sc-panel2 text-sc-ink2 border-sc-line2';
			default: return 'bg-sc-panel2 text-sc-ink2 border-sc-line2';
		}
	}

	function statusColor(status: string): string {
		switch (status) {
			case 'running': case 'processing': return 'text-emerald-400';
			case 'queued': case 'pending': return 'text-yellow-400';
			case 'succeeded': case 'completed': return 'text-emerald-400';
			case 'failed': return 'text-red-400';
			case 'cancelled': return 'text-sc-ink3';
			default: return 'text-sc-ink2';
		}
	}

	function asScan(data: unknown): Scan | null {
		if (data && typeof data === 'object' && 'progress_json' in data) return data as Scan;
		return null;
	}

	function jobHref(job: Job): string {
		return job.strategy_id ? `/lab/strategy/${encodeURIComponent(job.strategy_id)}` : '/lab';
	}

	// The tracker can pick up a job between dashboard polls.
	$: completedIds = new Set(recentJobs.map(job => job.id));
	$: trackedProcesses = accessLost ? [] : $activeProcesses.filter(proc => !completedIds.has(proc.id));
	$: trackedIds = new Set(trackedProcesses.map(proc => proc.id));
	$: backendJobs = runningJobs.filter(job => !trackedIds.has(job.id));
	$: totalActive = trackedProcesses.length + backendJobs.length;
	let completionFilter = '';
	$: completions = recentJobs.filter(job => !completionFilter || job.status === completionFilter);
	let reviewSearch = '';
	$: matches = codeReviewLog.filter(entry =>
		[entry.message, entry.detail?.agent_id, entry.detail?.description].join(' ').toLowerCase().includes(reviewSearch.trim().toLowerCase()));
</script>

<svelte:head><title>Operations | Forven</title></svelte:head>

<div class="work-page work-stack operations" data-testid="operations">
	<header class="work-heading">
		<div class="work-actions">
			<h1>Operations</h1>
			{#if activeTab === 'pipeline'}
				<span class="work-sub">{loading ? 'Loading…' : error ? 'Partial update' : 'Updated ' + syncedAt}</span>
			{/if}
		</div>
		<div class="work-actions">
			{#if activeTab === 'pipeline'}
				<button class="work-button" type="button" aria-label="Refresh processes" title="Refresh processes" disabled={refreshing} on:click={refresh}><AgentIcon name="refresh" /></button>
				<a class="work-button" href="/agents?tab=schedules"><AgentIcon name="schedules" />Agents → Schedules</a>
			{/if}
			<a class="work-button" href="/lab">Open The Forge →</a>
		</div>
	</header>
	<div class="work-tabs" role="group" aria-label="Operations sections">
		<button aria-pressed={activeTab === 'strategies'} on:click={() => selectTab('strategies')} data-testid="pipeline-tab-strategies"><AgentIcon name="overview" />Strategies</button>
		<button aria-pressed={activeTab === 'pipeline'} on:click={() => selectTab('pipeline')}><AgentIcon name="tasks" />Processes</button>
		<button aria-pressed={activeTab === 'code-review'} on:click={() => selectTab('code-review')}><AgentIcon name="brief" />Code Review</button>
	</div>

	{#if activeTab === 'code-review'}
		<!-- Code Review Log -->
		<div class="space-y-4">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<p class="text-xs text-sc-ink2">Agent code suggestions logged for manual review. Implement from your IDE.</p>
				<input class="work-select ml-auto" aria-label="Search code suggestions" type="search" placeholder="Search suggestions or agent" bind:value={reviewSearch} />
				<button type="button" class="work-button" on:click={loadCodeReviewLog} disabled={codeReviewLoading}>{codeReviewError ? 'Retry' : 'Refresh'}</button>
			</div>

			{#if codeReviewError}
				<div class="border border-red-900 bg-red-500/5 px-4 py-3 text-xs text-red-400">{codeReviewError}</div>
			{:else if codeReviewLoading}
				<div class="text-sc-ink3 text-xs animate-pulse">Loading code review log...</div>
			{:else if codeReviewLog.length === 0}
				<div class="rounded-md border border-sc-line bg-sc-panel p-8 text-center">
					<div class="text-sc-ink3 text-sm">No code suggestions yet.</div>
					<div class="text-sc-ink3 text-xs mt-1">Agents will log suggestions here when they identify code improvements.</div>
				</div>
			{:else}
				<div class="space-y-3">
					{#each matches as entry}
						<article class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-2">
							<div class="flex flex-wrap items-start justify-between gap-3 [overflow-wrap:anywhere]">
								<div class="flex-1 min-w-0">
									<div class="text-sm font-semibold text-sc-ink">{entry.message}</div>
									{#if entry.detail?.agent_id}
										<div class="text-[10px] text-sc-ink3 mt-1">Agent: {entry.detail.agent_id}{entry.detail.strategy_id ? ` | Strategy: ${entry.detail.strategy_id}` : ''}</div>
									{/if}
								</div>
								<div class="text-[10px] text-sc-ink3 whitespace-nowrap">{new Date(entry.created_at).toLocaleString()}</div>
							</div>
							{#if entry.detail?.description}
								<pre class="rounded-md text-[11px] text-sc-ink2 bg-sc-bg border border-sc-line p-3 max-h-48 overflow-auto whitespace-pre-wrap">{entry.detail.description}</pre>
							{/if}
						</article>
					{:else}
						<p class="work-card p-5">No matching suggestions. <button class="underline" on:click={() => reviewSearch = ''}>Clear search</button></p>
					{/each}
				</div>
			{/if}
		</div>
	{:else if activeTab === 'strategies'}
		<!-- Strategy funnel: why each strategy is where it is, what unblocks it -->
		<PipelineQueue />
		<LiveEngineReview />
		<PaperRevalidationQueue />
		<PipelineExplainBoard />
	{:else}

	{#if error}
		<div role="alert" class="border border-red-900 bg-red-500/5 px-4 py-3 text-xs text-red-400">{error} <button class="underline" on:click={refresh}>Retry</button></div>
	{/if}

		<!-- Autopilot Status -->
		<section class="rounded-md border border-sc-line bg-sc-panel overflow-hidden">
			<div class="work-card-heading">
				<h2 class="text-[14px] font-semibold text-sc-ink3">Autopilot</h2>
			</div>
			{#if overview?.autopilot}
				{@const ap = overview.autopilot}
				<div class="p-4 pt-3">
					<div class="flex items-center gap-2 mb-4">
						<span class="w-2 h-2 rounded-full {ap.running ? 'bg-emerald-400' : 'bg-sc-line2'}"></span>
						<span class="text-xs font-bold uppercase {ap.running ? 'text-emerald-400' : 'text-sc-ink3'}">
							{ap.running ? (ap.paused ? 'Paused' : 'Running') : 'Stopped'}
						</span>
						{#if ap.disabled_reason}
							<span class="text-[10px] text-red-400 ml-2">({ap.disabled_reason})</span>
						{/if}
					</div>
					<div class="workers">
						<div class="border border-sc-line p-3">
							<div class="text-[10px] uppercase text-sc-ink3 mb-1">Workers</div>
							<div class="text-xl font-bold text-sc-ink">{ap.active_workers}<span class="text-sc-ink3 text-sm">/{ap.worker_concurrency}</span></div>
							{#if ap.worker_concurrency > 0}
								<div class="mt-2 h-1 bg-sc-raise overflow-hidden">
									<div class="h-full bg-emerald-500" style="width: {(ap.active_workers / ap.worker_concurrency) * 100}%"></div>
								</div>
							{/if}
						</div>
						<div class="border border-sc-line p-3">
							<div class="text-[10px] uppercase text-sc-ink3 mb-1">Queued Jobs</div>
							<div class="text-xl font-bold {ap.queued_jobs > 0 ? 'text-yellow-400' : 'text-sc-ink'}">{ap.queued_jobs}</div>
						</div>
						<div class="border border-sc-line p-3">
							<div class="text-[10px] uppercase text-sc-ink3 mb-1">Dead Letters</div>
							<div class="text-xl font-bold {ap.dead_letter_jobs > 0 ? 'text-red-400' : 'text-sc-ink'}">{ap.dead_letter_jobs}</div>
						</div>
						<div class="border border-sc-line p-3">
							<div class="text-[10px] uppercase text-sc-ink3 mb-1">Health</div>
							<div class="text-xl font-bold {ap.health_ok ? 'text-emerald-400' : ap.health_ok === false ? 'text-red-400' : 'text-sc-ink3'}">
								{ap.health_ok ? 'OK' : ap.health_ok === false ? 'FAIL' : '--'}
							</div>
						</div>
					</div>
					{#if ap.last_tick_error}
						<div class="mt-3 text-xs text-red-300 rounded-lg border border-red-900 bg-red-500/5 px-3 py-2" title={ap.last_tick_error}>
							{ap.last_tick_error}
						</div>
					{/if}
				</div>
			{:else}
				<div class="px-4 py-8 text-center text-sc-ink3 text-xs">
					{loading ? 'Loading...' : 'Autopilot data unavailable.'}
				</div>
			{/if}
		</section>

	<div class="processes">
		<!-- Active Processes -->
		<section class="rounded-md border border-sc-line bg-sc-panel overflow-hidden">
			<div class="work-card-heading">
				<h2 class="text-[14px] font-semibold text-sc-ink3">Active Processes</h2>
				<span class="text-[11px] text-sc-ink3">{runningUnavailable ? 'Status unknown' : (runningCapped ? 'Showing ' : '') + totalActive + ' active or queued'}</span>
			</div>
			{#if runningUnavailable && totalActive === 0}
				<p class="p-4 text-sm">Waiting for job status.</p>
			{:else if totalActive === 0}
				<div class="px-4 py-8 text-center text-sc-ink3 text-xs">
					No active processes. Gauntlet runs, scans, and tournaments will appear here when running.
				</div>
			{:else}
				<div class="divide-y divide-sc-line">
					<!-- Frontend-tracked processes (backtests, scans, tournaments started from UI) -->
					{#each trackedProcesses as proc (proc.id)}
						{@const pct = progressPercent(proc)}
						<a href={proc.href} class="block px-4 py-3 hover:bg-sc-panel2 transition-colors">
							<div class="flex items-center gap-3">
								<span class="px-1.5 py-0.5 border font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {typeBadgeClass(proc.type)}">
									{proc.type}
								</span>
								<span class="text-sc-ink truncate flex-1">{proc.label}</span>
								<span class="text-[11px] {statusColor(proc.status)} font-medium">
									{proc.status}
								</span>
								<span class="text-[11px] text-sc-ink3 tabular-nums w-16 text-right">{elapsed(proc.addedAt)}</span>
							</div>
							{#if pct !== null}
								<div class="mt-2 h-1 bg-sc-raise overflow-hidden">
									<div
										class="h-full bg-emerald-500 transition-all duration-500"
										style="width: {pct}%"
									></div>
								</div>
								<div class="mt-1 text-[10px] text-sc-ink3 text-right">{pct}%</div>
							{/if}
							{#if proc.type === 'scan'}
								{@const scanData = asScan(proc.data)}
								{#if scanData?.progress_json?.best_sharpe}
									<div class="mt-1 text-[10px] text-sc-ink3">
										Best Sharpe: <span class="text-sc-ink">{scanData.progress_json.best_sharpe.toFixed(2)}</span>
										{#if scanData.progress_json?.completed_count != null}
											&middot; {scanData.progress_json.completed_count}/{scanData.total_combinations} combos
										{/if}
									</div>
								{/if}
							{/if}
						</a>
					{/each}
					<!-- Backend running/queued jobs not already in processTracker -->
					{#each backendJobs as job (job.id)}
						<a href={jobHref(job)} class="block px-4 py-3 hover:bg-sc-panel2 transition-colors">
							<div class="flex items-center gap-3">
								<span class="px-1.5 py-0.5 border font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {typeBadgeClass('job')}">
									{job.type || 'job'}
								</span>
								<span class="text-sc-ink truncate flex-1">
									{job.strategy_id || job.symbol || job.id}
								</span>
								<span class="text-[11px] {statusColor(job.status)} font-medium">
									{job.status}
								</span>
								<span class="text-[11px] text-sc-ink3 tabular-nums w-16 text-right">{timeAgo(job.created_at)}</span>
							</div>
							{#if job.progress}
								<div class="mt-1 text-[10px] text-sc-ink3 pl-5">{job.progress}</div>
							{/if}
						</a>
					{/each}
				</div>
			{/if}
		</section>

		<!-- Recent Completions -->
		<section class="rounded-md border border-sc-line bg-sc-panel overflow-hidden">
			<div class="work-card-heading">
				<h2 class="text-[14px] font-semibold text-sc-ink3">Recent Completions</h2>
				{#if recentJobs.length}
					<select class="work-select" aria-label="Filter recent jobs" bind:value={completionFilter}>
						<option value="">All outcomes</option><option value="failed">Failed</option><option value="succeeded">Succeeded</option>
					</select>
				{/if}
			</div>
			{#if historyUnavailable && recentJobs.length === 0}
				<p class="p-4 text-sm">Waiting for job history.</p>
			{:else if recentJobs.length === 0}
				<div class="px-4 py-8 text-center text-sc-ink3 text-xs">
					{loading ? 'Loading...' : 'No recent job completions.'}
				</div>
			{:else}
				<div class="divide-y divide-sc-line max-h-[400px] overflow-y-auto">
					{#each completions as job (job.id)}
						<div class="px-4 py-2.5 hover:bg-sc-panel2 transition-colors">
							<div class="flex flex-wrap items-center gap-2">
								{#if job.status === 'succeeded'}
									<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 flex-shrink-0"></span>
								{:else}
									<span class="w-1.5 h-1.5 rounded-full bg-red-400 flex-shrink-0"></span>
								{/if}
								<span class="text-xs text-sc-ink">{job.type || 'job'}</span>
								<span class="text-xs text-sc-ink2 truncate flex-1">
									{job.strategy_id || job.symbol || job.id}
								</span>
								<span class="text-xs {statusColor(job.status)}">{job.status}</span>
								<span class="text-[10px] text-sc-ink3 tabular-nums flex-shrink-0">{timeAgo(job.updated_at)}</span>
							</div>
							{#if job.status === 'failed'}
								<div class="flex gap-3 text-xs">
									{#if job.strategy_id}<a class="underline" href={'/lab/strategy/' + encodeURIComponent(job.strategy_id)}>Inspect strategy</a>{/if}
									<a class="underline" href="/pipeline?tab=code-review">Code review</a>
								</div>
							{/if}
							{#if job.status === 'failed' && job.error}
								<details class="mt-2 text-xs text-red-300"><summary class="cursor-pointer">Error details</summary><p class="mt-2 whitespace-pre-wrap">{job.error}</p></details>
							{/if}
						</div>
					{:else}
						<p class="p-4 work-sub">No matching completions. <button class="underline" on:click={() => completionFilter = ''}>Show all</button></p>
					{/each}
				</div>
			{/if}
		</section>

	</div>
	{/if}
</div>

<style>
	.work-card-heading h2 { font-size: 15px; }
	.work-card-heading select { min-height: 30px; padding-block: 3px; }
	.work-card-heading span { color: #a4b5cc; font-size: 12px; }
	.processes, .workers { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(min(100%,435px),1fr)); align-items: start; }
	.workers { grid-template-columns: repeat(auto-fit,minmax(min(100%,155px),1fr)); gap: 10px; align-items: stretch; }
	.workers > div { border-radius: 10px; background: #0d1520; }
	.workers > div > div:first-child { font-size: 13px; text-transform: none; }
	.processes a > div:first-child { flex-wrap: wrap; gap: 8px; }
	.processes a > div:first-child > span { border-radius: 6px; }
	.processes a > div:first-child > span:nth-child(2) { min-width: min(100%,120px); white-space: normal; }
	.processes a:hover { color: #8dbfff; }
	.workers .h-1, .processes .h-1 { border-radius: 5px; }
</style>
