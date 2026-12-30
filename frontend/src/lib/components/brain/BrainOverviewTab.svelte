<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		getBrainOverview,
		triggerBrainCycle,
		type BrainAttentionItem,
		type BrainOverview, type BrainActivityRow, type BrainOverviewTask,
		type BrainRepeatedFailure,
		type BrainScheduleSummary
	} from '$lib/api/brain';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { setAgentEnabled } from '$lib/api/agentsHub';
	import { addToast } from '$lib/stores/processTracker';
	import { forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';

	let overview: BrainOverview | null = null;
	let loading = true;
	let error = '';
	let refreshing = false;
	let stale = false;
	let triggering = false;
	let togglingEnabled = false;
	let realtime: RealtimeRefreshController | null = null;

	async function load(silent = false): Promise<void> {
		if (refreshing || (silent && loading)) return;
		if (silent) refreshing = true;
		else loading = true;
		try {
			overview = await getBrainOverview();
			stale = false;
			error = '';
		} catch (err) {
			stale = Boolean(overview);
			if (!overview) {
				error = err instanceof Error ? err.message : 'Failed to load Brain overview.';
			}
		} finally {
			loading = false;
			refreshing = false;
		}
	}

	async function handleRunNow(): Promise<void> {
		if (triggering || togglingEnabled || refreshing || stale || !overview?.status?.enabled) return;
		triggering = true;
		try {
			const res = await triggerBrainCycle();
			if (res.already_pending) {
				addToast(`A Brain cycle is already ${res.status} (task #${res.task_id}).`, 'info');
			} else {
				addToast(`Queued Brain cycle (task #${res.task_id}).`, 'success');
			}
			await load(true);
		} catch (err) {
			addToast(err instanceof Error ? err.message : 'Failed to queue Brain cycle.', 'error');
		} finally {
			triggering = false;
		}
	}

	async function handleToggleEnabled(): Promise<void> {
		if (triggering || togglingEnabled || refreshing || stale || !overview?.status) return;
		const currentlyEnabled = overview.status.enabled;
		togglingEnabled = true;
		try {
			await setAgentEnabled('brain', !currentlyEnabled);
			addToast(currentlyEnabled ? 'Brain agent paused. Existing cycles and schedules are unchanged.' : 'Brain agent resumed.', 'success');
			await load(true);
		} catch (err) {
			addToast(err instanceof Error ? err.message : 'Failed to update Brain state.', 'error');
		} finally {
			togglingEnabled = false;
		}
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	function memoryLines(body: string): string[] {
		return body
			.split('\n')
			.map((line) => line.trim())
			.filter(Boolean)
			.slice(0, 10);
	}

	function nextSchedule(schedules: BrainScheduleSummary[]): BrainScheduleSummary | null {
		const active = schedules.filter((s) => s.enabled && s.next_run_at);
		if (active.length === 0) return schedules.find((s) => s.enabled) ?? null;
		return active.sort((a, b) => String(a.next_run_at).localeCompare(String(b.next_run_at)))[0];
	}

	function modelLabel(provider: string | null | undefined, modelId: string | null | undefined): string {
		if (provider && modelId) return `${provider} / ${modelId}`;
		return modelId || provider || 'Default routing';
	}

	function strategyHref(task: BrainOverviewTask): string | null {
		return task.strategy_id ? `/lab/strategy/${encodeURIComponent(task.strategy_id)}` : null;
	}

	function taskLabel(task: BrainOverviewTask): string {
		return task.display_id || taskDisplayId(task.id);
	}

	const PILL = 'rounded border px-1.5 py-px font-plex-cond text-[10.5px] font-medium uppercase tracking-[0.06em]';
	const PANEL = 'min-w-0 [overflow-wrap:anywhere] rounded-md border border-sc-line bg-sc-panel p-3.5';
	const PANEL_HEAD = 'mb-3 flex items-baseline justify-between gap-3';
	const PANEL_TITLE = 'm-0 text-[13px] font-medium text-sc-ink';
	const PANEL_AUX = 'text-[11px] text-sc-ink3';
	const PANEL_LINK = 'text-[12px] text-sc-ink2 transition-colors hover:text-sc-ink hover:underline';
	const ROW = 'rounded-md border border-sc-line bg-sc-panel2 px-3 py-2.5';
	const EMPTY_INLINE = 'm-0 text-[12.5px] text-sc-ink3';
	const PRIMARY =
		'rounded-md bg-sc-ink px-3 py-1.5 text-[12px] font-medium text-sc-bg transition-colors hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40';
	const BUTTON =
		'rounded-md border border-sc-line2 px-3 py-1.5 text-[12px] text-sc-ink2 transition-colors hover:border-sc-ink hover:text-sc-ink disabled:cursor-not-allowed disabled:opacity-50';

	function attentionClass(item: BrainAttentionItem): string {
		const base = 'flex flex-wrap items-start justify-between gap-3 rounded-md border px-3 py-2.5';
		const severity = item.severity || 'info';
		if (severity === 'critical') return `${base} border-[#e5574f]/40 bg-[#e5574f]/10`;
		if (severity === 'warning') return `${base} border-[#e7b24a]/40 bg-[#e7b24a]/10`;
		return `${base} border-sc-line bg-sc-panel2`;
	}

	function outcomeClass(outcome: string | null | undefined): string {
		switch ((outcome ?? '').toLowerCase()) {
			case 'success':
				return `${PILL} border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]`;
			case 'failure':
			case 'failed':
			case 'timed_out':
				return `${PILL} border-[#e5574f]/40 bg-[#e5574f]/10 text-[#f2956f]`;
			case 'mixed':
			case 'retried':
				return `${PILL} border-[#e7b24a]/40 bg-[#e7b24a]/10 text-[#e7b24a]`;
			case 'no_action':
				return `${PILL} border-sc-line bg-transparent text-sc-ink3`;
			default:
				return `${PILL} border-sc-line2 bg-sc-raise text-sc-ink2`;
		}
	}

	function statusClass(status: string | null | undefined): string {
		const normalized = (status || 'pending').toLowerCase();
		if (normalized === 'failed') return `${PILL} border-[#e5574f]/40 bg-[#e5574f]/10 text-[#f2956f]`;
		if (normalized === 'blocked' || normalized === 'paused_manual')
			return `${PILL} border-[#e7b24a]/40 bg-[#e7b24a]/10 text-[#e7b24a]`;
		if (normalized === 'running') return `${PILL} border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]`;
		if (normalized === 'done' || normalized === 'reviewed')
			return `${PILL} border-[#3cc48f]/25 bg-[#3cc48f]/5 text-[#3cc48f]`;
		return `${PILL} border-sc-line2 bg-sc-raise text-sc-ink2`;
	}

	function shortMessage(row: BrainActivityRow): string {
		const max = 180;
		return row.message.length > max ? `${row.message.slice(0, max)}...` : row.message;
	}

	function failureLabel(row: BrainRepeatedFailure): string {
		return row.type || 'unknown';
	}

	$: status = overview?.status;
	$: brainEnabled = status?.enabled === true;
	$: runningCycles = status?.running_cycles ?? 0;
	$: pendingCycles = status?.pending_cycles ?? 0;
	$: primarySchedule = status ? nextSchedule(status.schedules) : null;
	$: lastCycle = status?.last_cycle ?? null;

	onMount(() => {
		void load(false);
		realtime = createRealtimeRefresh(() => load(true), {
			fallbackMs: 30000,
			wsDebounceMs: 1200, seeded: true
		});
		realtime.start();
	});

	onDestroy(() => {
		realtime?.stop();
	});
</script>

<div class="flex min-w-0 flex-col gap-3 [overflow-wrap:anywhere]">
	{#if loading}
		<div class="rounded-md border border-dashed border-sc-line p-4 text-center text-[13px] text-sc-ink3">Loading Brain overview…</div>
	{:else if error}
		<div class="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-[#e5574f]/40 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f2956f]" role="alert">
			<strong class="font-medium">Failed to load overview:</strong>
			{error}
			<button type="button" class="rounded-md border border-[#e5574f]/40 px-2.5 py-1 text-[12px] text-[#f2956f] transition-colors hover:border-[#f2956f]" on:click={() => load(false)}>Retry</button>
		</div>
	{:else if overview}
		{#if stale}
			<p class="m-0 rounded-md border border-[#e7b24a]/40 px-3 py-2 text-[13px] text-[#e7b24a]" role="status">The last refresh failed. Counts may be out of date. <button type="button" class="underline" on:click={() => void load(true)}>Retry</button></p>
		{/if}
		<!-- Brain Status & Control Strip -->
		<section class="flex flex-col justify-between gap-3 rounded-md border border-sc-line bg-sc-panel p-4 lg:flex-row lg:items-center">
			<div class="min-w-0 space-y-1.5">
				<div class="flex flex-wrap items-center gap-2">
					<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Brain Console</span>
					{#if !status}
						<span class={PILL}>Agent status unavailable</span>
					{:else if runningCycles > 0}
						<span class={`${PILL} border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]`}>Running cycle</span>
					{:else if !brainEnabled}
						<span class={`${PILL} border-[#e7b24a]/40 bg-[#e7b24a]/10 text-[#e7b24a]`}>Agent paused</span>
					{:else}
						<span class={`${PILL} border-[#3cc48f]/30 bg-[#3cc48f]/10 text-[#3cc48f]`}>Enabled</span>
					{/if}
					{#if pendingCycles > 0}
						<span class={`${PILL} border-sc-line2 bg-sc-raise text-sc-ink2`}>{pendingCycles} queued</span>
					{/if}
					<span class="text-[11px] text-sc-ink3">
						{$forvenWsConnected ? 'Streaming' : 'Polling'}
					</span>
				</div>
				<div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12.5px] text-sc-ink2">
					<span>
						Model: <strong class="font-plex-mono font-normal text-sc-ink">{modelLabel(status?.provider, status?.model_id)}</strong>
					</span>
					{#if primarySchedule}
						<span>
							Schedule: <strong class="font-plex-mono font-normal text-sc-ink">{primarySchedule.schedule_expr}</strong>
							{#if primarySchedule.next_run_at}
								<span class="text-sc-ink3"> · next {formatTimestamp(primarySchedule.next_run_at)}</span>
							{/if}
						</span>
					{/if}
				</div>
			</div>

			<div class="flex min-w-0 flex-wrap items-center gap-2">
				<button
					type="button"
					class={PRIMARY}
					on:click={handleRunNow}
					disabled={triggering || togglingEnabled || refreshing || stale || !brainEnabled}
					title={!brainEnabled ? 'Resume Brain before triggering a cycle' : 'Queue an immediate Brain cycle'}
				>
					{triggering ? 'Queueing…' : 'Run cycle now'}
				</button>
				<button
					type="button"
					class={BUTTON}
					on:click={handleToggleEnabled}
					disabled={triggering || togglingEnabled || refreshing || stale || !status}
				>
					{togglingEnabled ? 'Updating…' : brainEnabled ? 'Pause Brain agent' : 'Resume Brain agent'}
				</button>
				<button type="button" class={BUTTON} on:click={() => load(true)} disabled={refreshing}>
					{refreshing ? 'Refreshing…' : 'Refresh'}
				</button>
			</div>
		</section>

		<p class="m-0 text-xs leading-relaxed text-sc-ink3">
			Running a cycle may use paid AI calls and queue research. Pausing the agent leaves queued work,
			schedules and trading unchanged. <a class="underline" href="/agents?tab=schedules">Manage schedules</a>
		</p>
		<!-- KPI Strip -->
		<section class="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-sc-line bg-sc-line md:grid-cols-4" aria-label="Brain overview stats">
			<a class="flex flex-col gap-0.5 bg-sc-panel px-3.5 py-2.5 transition-colors hover:bg-sc-hover" href="/brain?tab=decisions">
				<span class="text-[11px] text-sc-ink3">Decisions</span>
				<strong class="font-plex-mono text-[18px] font-normal text-sc-ink">{overview.stats.decisions}</strong>
			</a>
			<a class="flex flex-col gap-0.5 bg-sc-panel px-3.5 py-2.5 transition-colors hover:bg-sc-hover" href="/brain?tab=memory">
				<span class="text-[11px] text-sc-ink3">Working Notes</span>
				<strong class="font-plex-mono text-[18px] font-normal text-sc-ink">{overview.memory.char_count}/{overview.memory.cap}</strong>
			</a>
			<a class="flex flex-col gap-0.5 bg-sc-panel px-3.5 py-2.5 transition-colors hover:bg-sc-hover" href="/agents?tab=tasks">
				<span class="text-[11px] text-sc-ink3">Active Brain runs</span>
				<strong class="font-plex-mono text-[18px] font-normal text-sc-ink">{overview.stats.active_tasks}</strong>
			</a>
			<a class="flex flex-col gap-0.5 bg-sc-panel px-3.5 py-2.5 transition-colors hover:bg-sc-hover" href="/agents#decisions">
				<span class="text-[11px] text-sc-ink3">Waiting for you</span>
				<strong class="font-plex-mono text-[18px] font-normal text-sc-ink">{overview.stats.pending_approvals}</strong>
			</a>
		</section>

		<!-- Needs Attention + Latest Cycle -->
		<div class="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1.2fr)_minmax(280px,0.8fr)]">
			<section class={PANEL}>
				<header class={PANEL_HEAD}>
					<h3 class={PANEL_TITLE}>Needs Attention</h3>
					<span class={`font-plex-mono ${PANEL_AUX}`}>{overview.attention.length}</span>
				</header>
				{#if overview.attention.length === 0}
					<p class={EMPTY_INLINE}>No attention signals right now.</p>
				{:else}
					<ul class="m-0 flex list-none flex-col gap-2 p-0">
						{#each overview.attention as item}
							<li class={attentionClass(item)}>
								<div class="min-w-0 flex-1">
									<strong class="block text-[13px] font-medium text-sc-ink">{item.title}</strong>
									<p class="m-0 mt-1 break-words text-[12.5px] leading-snug text-sc-ink2">{item.detail}</p>
								</div>
								<div class="flex shrink-0 flex-col items-end gap-1">
									<span class="whitespace-nowrap font-plex-cond text-[11px] uppercase tracking-[0.06em] text-sc-ink3">{item.kind}</span>
									{#if item.href}
										<a class="whitespace-nowrap text-[12px] text-sc-ink underline-offset-2 hover:underline" href={item.href}>
											{item.action_label || 'Inspect'} →
										</a>
									{/if}
								</div>
							</li>
						{/each}
					</ul>
				{/if}
			</section>

			<section class={PANEL}>
				<header class={PANEL_HEAD}>
					<h3 class={PANEL_TITLE}>Latest Cycle</h3>
					<a class={PANEL_LINK} href="/brain?tab=decisions">All decisions →</a>
				</header>
				{#if lastCycle}
					<div class={`flex flex-col gap-2 ${ROW}`}>
						<div class="flex flex-wrap items-center gap-2 text-[12px]">
							<a
								class="font-plex-mono text-sc-ink hover:underline"
								href={`/brain?tab=decisions&d_id=${lastCycle.id}`}
							>
								{lastCycle.cycle_id ?? `#${lastCycle.id}`}
							</a>
							<span class={outcomeClass(lastCycle.outcome_display)}>
								{lastCycle.outcome_display.replace('_', ' ')}
							</span>
							<span class="text-[11px] text-sc-ink3 sm:ml-auto">{formatTimestamp(lastCycle.created_at)}</span>
						</div>
						<p class="m-0 break-words text-[12.5px] leading-snug text-sc-ink2">
							{#if lastCycle.situation_summary}
								{lastCycle.situation_summary.length > 220
									? `${lastCycle.situation_summary.slice(0, 220)}…`
									: lastCycle.situation_summary}
							{:else}
								No situation summary recorded.
							{/if}
						</p>
						<div class="flex items-center justify-between text-[11.5px] text-sc-ink3">
							<span>{lastCycle.linked_task_count} linked {lastCycle.linked_task_count === 1 ? 'task' : 'tasks'}</span>
							<a class="text-sc-ink2 hover:text-sc-ink hover:underline" href={`/brain?tab=decisions&d_id=${lastCycle.id}`}>
								Inspect cycle →
							</a>
						</div>
					</div>
				{:else}
					<p class={EMPTY_INLINE}>No Brain cycles recorded yet.</p>
				{/if}
			</section>
		</div>

		<!-- Working Notes Snapshot + Schedules & Repeated Failures -->
		<div class="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1.2fr)_minmax(280px,0.8fr)]">
			<section class={PANEL}>
				<header class={PANEL_HEAD}>
					<div>
						<h3 class={PANEL_TITLE}>Working Notes Snapshot</h3>
						<span class="text-[11px] text-sc-ink3">
							Updated by {overview.memory.updated_by ?? '—'} at {formatTimestamp(overview.memory.updated_at)}
						</span>
					</div>
					<a class={PANEL_LINK} href="/brain?tab=memory">Edit notes →</a>
				</header>
				{#if overview.memory.body}
					<ul class="m-0 flex list-none flex-col gap-1.5 p-0">
						{#each memoryLines(overview.memory.body) as line}
							<li class="break-words text-[13px] leading-snug text-sc-ink">{line}</li>
						{/each}
					</ul>
				{:else}
					<p class={EMPTY_INLINE}>Brain Working Notes are empty.</p>
				{/if}
			</section>

			<div class="flex flex-col gap-3">
				<section class={PANEL}>
					<header class={PANEL_HEAD}>
						<h3 class={PANEL_TITLE}>Brain Schedules</h3>
						<a class={PANEL_LINK} href="/agents?tab=schedules">Manage →</a>
					</header>
					{#if status && status.schedules.length > 0}
						<ul class="m-0 flex list-none flex-col gap-2 p-0">
							{#each status.schedules as sched (sched.id)}
								<li class={ROW}>
									<div class="flex flex-wrap items-center justify-between gap-2">
										<span class="text-[12.5px] font-medium text-sc-ink">{sched.name}</span>
										<span class={`${PILL} ${sched.enabled ? 'border-[#3cc48f]/30 bg-[#3cc48f]/10 text-[#3cc48f]' : 'border-sc-line2 bg-sc-raise text-sc-ink3'}`}>
											{sched.enabled ? 'enabled' : 'paused'}
										</span>
									</div>
									<div class="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[11.5px] text-sc-ink3">
										<span class="font-plex-mono text-sc-ink2">{sched.schedule_expr}</span>
										{#if sched.next_run_at}
											<span>next {formatTimestamp(sched.next_run_at)}</span>
										{/if}
									</div>
									{#if sched.last_error}
										<p class="m-0 mt-1 truncate font-plex-mono text-[11px] text-[#f2956f]">{sched.last_error}</p>
									{/if}
								</li>
							{/each}
						</ul>
					{:else}
						<p class={EMPTY_INLINE}>No Brain schedules configured.</p>
					{/if}
				</section>

				<section class={PANEL}>
					<header class={PANEL_HEAD}>
						<h3 class={PANEL_TITLE}>Repeated Failures (24h)</h3>
						<a class={PANEL_LINK} href="/agents?tab=tasks&status=failed">All runs →</a>
					</header>
					{#if overview.repeated_failures.length === 0}
						<p class={EMPTY_INLINE}>No task types with 3 or more Brain-assigned failures in the last 24h.</p>
					{:else}
						<ul class="m-0 flex list-none flex-col gap-2 p-0">
							{#each overview.repeated_failures as failure}
								<li class={`flex items-center justify-between gap-4 ${ROW}`}>
									<span class="min-w-0 break-words text-[13px] text-sc-ink">{failureLabel(failure)}</span>
									<strong class="font-plex-mono text-[15px] font-normal text-[#f2956f]">{failure.count}</strong>
								</li>
							{/each}
						</ul>
					{/if}
				</section>
			</div>
		</div>
		<section class={PANEL}>
			<header class={PANEL_HEAD}>
				<h3 class={PANEL_TITLE}>Active Brain-Assigned Runs</h3>
				<a class={PANEL_LINK} href="/agents?tab=tasks">Open Runs</a>
			</header>
			{#if overview.active_tasks.length === 0}
				<p class={EMPTY_INLINE}>No pending, running, blocked, or failed Brain-assigned tasks.</p>
			{:else}
				<ul class="m-0 flex list-none flex-col gap-2 p-0">
					{#each overview.active_tasks as task (task.id)}
						<li class={ROW}>
							<div class="flex flex-wrap items-center gap-2 text-[11.5px] text-sc-ink2">
								<a class="font-plex-mono text-sc-ink2 transition-colors hover:text-sc-ink hover:underline" href={taskHref(task, '/brain')}>{taskLabel(task)}</a>
								<span class={statusClass(task.status)}>{task.status ?? 'pending'}</span>
								<span class={`${PILL} border-sc-line2 bg-sc-raise text-sc-ink2`}>{task.type ?? '-'}</span>
								<span class="text-sc-ink3 sm:ml-auto">{formatTimestamp(task.created_at)}</span>
							</div>
							<div class="mt-1.5 text-[13px] leading-snug text-sc-ink">{task.title ?? 'Untitled task'}</div>
							<div class="mt-1.5 flex min-w-0 flex-wrap items-center gap-2 text-[11.5px] text-sc-ink2">
								<span>{task.agent_id ?? '-'}</span>
								{#if task.strategy_id}
									<a class="font-plex-mono text-sc-ink2 transition-colors hover:text-sc-ink hover:underline" href={strategyHref(task)}>{task.strategy_id}</a>
								{/if}
								{#if task.error}
									<span class="max-w-full truncate text-[#f2956f]">{task.error}</span>
								{/if}
							</div>
						</li>
					{/each}
				</ul>
			{/if}
		</section>

			<section class={PANEL}>
				<header class={PANEL_HEAD}>
					<h3 class={PANEL_TITLE}>Recent Brain Activity</h3>
					<span class={`font-plex-mono ${PANEL_AUX}`}>{overview.activity.length}</span>
				</header>
				{#if overview.activity.length === 0}
					<p class={EMPTY_INLINE}>No Brain activity yet.</p>
				{:else}
					<ul class="m-0 flex list-none flex-col gap-2 p-0">
						{#each overview.activity.slice(0, 12) as row (row.id)}
							<li class={ROW}>
								<div class="flex flex-wrap items-center gap-2 text-[11.5px] text-sc-ink2">
									<span class={`${PILL} border-sc-line2 bg-sc-raise text-sc-ink2`}>{row.level}</span>
									<span>{row.source ?? '-'}</span>
									<span class="text-sc-ink3 sm:ml-auto">{formatTimestamp(row.created_at)}</span>
								</div>
								<p class="m-0 mt-1.5 break-words text-[13px] leading-snug text-sc-ink">{shortMessage(row)}</p>
							</li>
						{/each}
					</ul>
				{/if}
			</section>
	{/if}
</div>
