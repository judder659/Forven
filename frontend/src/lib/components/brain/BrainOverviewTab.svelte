<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { getBrainOverview, getBrainDecision, triggerBrainCycle, type BrainDecisionDetail, type BrainOverview } from '$lib/api/brain';
	import { ApiError } from '$lib/api/core';
	import { setAgentEnabled } from '$lib/api/agentsHub';
	import { addToast } from '$lib/stores/processTracker';
	import { forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import { agentLabel } from '../tasks/taskSummary';
	import { providerLabel, typeLabel } from '$lib/utils/agentsHub/agents';
	import { jobCadence } from '$lib/utils/agentsHub/schedules';
	import { parseUtc, shortDateTime, ago } from '$lib/utils/forge/time';
	import { plural } from '$lib/utils/agentsHub/format';
	import { schedulerStatusFailed } from '$lib/utils/schedule';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import LatestDecision from './LatestDecision.svelte';
	import BrainWork from './BrainWork.svelte';
	import BrainActivity from './BrainActivity.svelte';

	let overview: BrainOverview | null = null;
	let detail: BrainDecisionDetail | null = null;
	let incomplete = false;
	let error = '';
	let refreshing = false;
	let stale = false;
	let triggering = false;
	let togglingEnabled = false;
	let realtime: RealtimeRefreshController | null = null;
	let now = Date.now();
	let lastRead = 0;
	let revision = 0;
	let disposed = false;

	function denied(err: unknown) {
		return err instanceof ApiError && [401, 403].includes(err.status);
	}

	function clear() {
		overview = null;
		detail = null;
		error = 'Sign in to view Brain.';
	}

	// Read the decision separately so slow or missing evidence cannot block the
	// console. Only its explicit links show what the cycle actually delegated.
	async function readDecision(id: number, request: number) {
		try {
			const row = await getBrainDecision(id);
			if (request !== revision) return;
			if (row.id !== id || !Array.isArray(row.linked_tasks)) throw new Error();
			detail = row;
			lastRead = Date.now();
			incomplete = false;
		} catch (err) {
			if (request !== revision) return;
			if (denied(err)) clear();
			else {
				detail = null;
				incomplete = true;
			}
		}
	}

	async function load(force = false) {
		if (disposed || refreshing) return;
		refreshing = true;
		try {
			const result = await getBrainOverview();
			if (disposed) return;
			const previous = overview?.status?.last_cycle;
			const current = result.status?.last_cycle;
			overview = result;
			now = Date.now();
			stale = false;
			error = '';
			const changed = previous?.id !== current?.id || previous?.outcome_display !== current?.outcome_display
				|| previous?.linked_task_count !== current?.linked_task_count;
			if (changed || !current) {
				revision++;
				detail = null;
				incomplete = false;
			}
			if (current && (changed || force || now - lastRead >= 30_000)) {
				lastRead = now;
				void readDecision(current.id, ++revision);
			}
		} catch (err) {
			if (disposed) return;
			revision++;
			if (denied(err)) clear();
			else if (overview) {
				stale = true;
				if (!detail && overview.status?.last_cycle) incomplete = true;
			}
			else error = 'Brain overview couldn’t be loaded.';
		} finally {
			refreshing = false;
		}
	}

	async function handleRunNow(): Promise<void> {
		if (triggering || togglingEnabled || refreshing || stale || !overview?.status?.enabled) return;
		triggering = true;
		try {
			const res = await triggerBrainCycle();
			if (res?.ok !== true || !Number.isSafeInteger(res.task_id) || res.task_id <= 0
				|| (res.queued === true) === (res.already_pending === true)) {
				throw new Error('The server did not confirm the Brain cycle. Review the queue before retrying.');
			}
			if (res.already_pending) {
				addToast(`A Brain cycle is already ${res.status} (task #${res.task_id}).`, 'info');
			} else {
				addToast(`Queued Brain cycle (task #${res.task_id}).`, 'success');
			}
			await load(true);
		} catch (err) {
			addToast(err instanceof Error ? err.message : 'Failed to queue Brain cycle.', 'error');
			if (denied(err)) {
				revision++;
				clear();
			} else {
				await load(true);
			}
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
			if (denied(err)) {
				revision++;
				clear();
			} else {
				await load(true);
			}
		} finally {
			togglingEnabled = false;
		}
	}

	$: status = overview?.status;
	$: busy = triggering || togglingEnabled || refreshing;
	$: running = status?.running_cycles ?? 0;
	$: pending = status?.pending_cycles ?? 0;
	$: schedules = status?.schedules ?? [];
	$: next = schedules.filter(row => row.enabled && parseUtc(row.next_run_at) !== null)
		.sort((a, b) => parseUtc(a.next_run_at)! - parseUtc(b.next_run_at)!)[0];

	onMount(() => {
		void load(true);
		realtime = createRealtimeRefresh(() => triggering || togglingEnabled ? undefined : load(), {
			fallbackMs: 30_000, wsDebounceMs: 1200, seeded: true, pollWhenWsOfflineOnly: false
		});
		realtime.start();
	});

	onDestroy(() => {
		disposed = true;
		revision++;
		realtime?.stop();
	});
</script>

<div class="overview">
	{#if error}
		<p class="notice" role="alert">{error} <button type="button" disabled={refreshing} on:click={() => load(true)}>Retry</button></p>
	{:else if !overview}
		<p class="card" role="status">Reading Brain activity…</p>
	{:else}
		{#if stale}
			<p class="notice" role="status">The last refresh failed. Counts may be out of date. <button type="button" disabled={refreshing} on:click={() => load(true)}>Retry</button></p>
		{/if}
		<div class="grid-layout">
			<LatestDecision cycle={status?.last_cycle ?? null} {detail} {incomplete} {now} total={overview.stats.decisions} />
			<section class="card runtime" aria-label="Cycle controls">
				<header>
					<h2>Brain agent</h2>
					<span class="status" class:enabled={status?.enabled}>
						{!status ? 'Status unavailable' : !status.enabled ? 'Paused' : running ? 'Running' : 'Enabled'}
					</span>
					<button type="button" class="refresh" aria-label="Refresh" title={$forvenWsConnected ? 'Streaming · Refresh now' : 'Polling · Refresh now'} on:click={() => load(true)} disabled={busy}>
						<AgentIcon name="refresh" />{refreshing ? 'Refreshing…' : 'Refresh'}
					</button>
				</header>
				{#if status}
					<dl>
						<dt>Model</dt>
						<dd>{[status.model_id || 'Default routing', status.provider && providerLabel(status.provider)].filter(Boolean).join(' · ')}</dd>
						<dt>Cycles</dt>
						<dd>{running} running · {pending} queued</dd>
						{#if next}<dt>Schedule</dt><dd>{jobCadence(next)}</dd>{/if}
						<dt>Next scheduled</dt>
						<dd>{next ? shortDateTime(next.next_run_at) : schedules.some(row => row.enabled) ? 'Time unavailable' : 'None'}</dd>
					</dl>
				{/if}
				<div class="controls">
					<button type="button" class="primary" on:click={handleRunNow} disabled={busy || stale || !status?.enabled}>
						{triggering ? 'Queueing…' : 'Run cycle now'}
					</button>
					<button type="button" on:click={handleToggleEnabled} disabled={busy || stale || !status}>
						{togglingEnabled ? 'Updating…' : status?.enabled === false ? 'Resume Brain agent' : 'Pause Brain agent'}
					</button>
				</div>
				<p class="hint">A cycle may use paid models and queue research. Pausing leaves existing work, schedules and trading unchanged.</p>
			</section>
		</div>
		<div class="grid-layout lower">
			<div class="stack">
				<BrainWork {overview} {now} />
				<BrainActivity activity={overview.activity} />
			</div>
			<div class="stack secondary">
				<section class="card signals">
					<header>
						<h2>Needs you</h2>
						{#if overview.stats.pending_approvals && !overview.attention.some(item => item.href === '/agents#decisions')}
							<a href="/agents#decisions">{plural(overview.stats.pending_approvals, 'approval')} →</a>
						{/if}
					</header>
					{#each overview.attention as item}
						<div class="signal" data-severity={item.severity}>
							<details>
								<summary>{item.title}</summary>
								<p>{item.detail}</p>
							</details>
							{#if item.href}
								<a href={item.href}>{item.action_label || 'Inspect'} →</a>
							{/if}
						</div>
					{:else}
						<p class="mt-2">No issues flagged by Brain.</p>
					{/each}
					{#if overview.repeated_failures.length}
						<details class="failures">
							<summary>Repeated failures · last 24h</summary>
							{#each overview.repeated_failures as row}
								<p class="capitalize">{typeLabel(row.type, row.count)} · {row.count}</p>
							{/each}
							<a href="/agents?tab=tasks&status=failed">Inspect failed runs →</a>
						</details>
					{/if}
				</section>
				<section class="card">
					<header>
						<h2>Working notes</h2>
						<a href="/brain?tab=memory">Open notes →</a>
					</header>
					<p class="notes">{overview.memory.body.trim() || 'No working notes yet.'}</p>
					<div class="row hint">
						{#if overview.memory.updated_at}
							<span>Updated {ago(overview.memory.updated_at, now)}{overview.memory.updated_by ? ' by ' + agentLabel(overview.memory.updated_by) : ''}</span>
						{/if}
						<span>{overview.memory.char_count} / {overview.memory.cap} characters</span>
					</div>
				</section>
				<section class="card">
					<header><h2>Cycle schedules</h2><a href="/agents?tab=schedules">Manage →</a></header>
					{#each schedules as job (job.id)}
						<div class="schedule">
							<div class="row"><strong>{job.name}</strong><span>{job.enabled ? jobCadence(job) : 'Paused'}</span></div>
							{#if job.enabled && job.next_run_at}<p>Next · {shortDateTime(job.next_run_at)}</p>{/if}
							{#if job.enabled && schedulerStatusFailed(job.last_status)}
								<p class="issue">{job.last_error?.trim() || 'The last run failed.'}</p>
							{/if}
						</div>
					{:else}
						<p class="mt-2">{status ? 'No cycles scheduled.' : 'Schedules unavailable.'}</p>
					{/each}
				</section>
			</div>
		</div>
	{/if}
</div>

<style>
	.overview { container: brain / inline-size; display: flex; flex-direction: column; gap: 16px; color: #a4b5cc; font-size: 13px; line-height: 1.5; }
	.grid-layout { display: grid; gap: 16px; grid-template-columns: minmax(0, 1.85fr) minmax(345px, 1fr); }
	.stack { display: flex; flex-direction: column; min-width: 0; gap: 16px; }
	.card { background: #101824; border-radius: 14px; border: 1px solid #253146; padding: 18px 20px; min-width: 0; }
	.runtime { display: flex; flex-direction: column; }
	header, .row, .controls, .status, .refresh, .signal { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
	header, .row, .signal { justify-content: space-between; }
	h2 { font-size: 16px; font-weight: 600; color: #e9f1fe; }
	a, .notice button { color: #8dbfff; }
	a:hover, summary:hover, .notice button:hover { color: #c7e2ff; }
	.status { gap: 6px; font-size: 12px; }
	.status::before { content: ''; width: 6px; height: 6px; background: currentColor; border-radius: 50%; }
	.enabled { color: #61debc; }
	.refresh { font-size: 12px; gap: 6px; margin-left: auto; }
	.refresh:hover { color: #e9f1fe; }
	dl { display: grid; grid-template-columns: auto minmax(0,1fr); gap: 10px 14px; margin: 15px 0 18px; flex-grow: 1; align-items: center; }
	dd, strong { font-weight: 500; color: #e1ebf9; }
	dd { text-align: right; }
	.controls { margin-top: auto; }
	.controls button { flex: 1 1 auto; font-weight: 500; padding: 8px 10px; border: 1px solid #33425a; border-radius: 8px; color: #d4e3f9; background: #172233; }
	.controls .primary { color: #09192d; background: #93c4ff; font-weight: 600; border-color: #aed4ff; }
	.controls button:not(:disabled):hover { filter: brightness(1.14); }
	button:disabled { opacity: .55; }
	.hint { margin-top: 10px; font-size: 12px; }
	.notice { border: 1px solid #5d492f; color: #f5c491; padding: 12px 16px; border-radius: 10px; }
	.signal, .schedule, .failures { border-top: 1px solid #253146; padding-top: 12px; margin-top: 12px; }
	.signal { align-items: baseline; }
	.signal details { flex: 1 1 175px; }
	summary { color: #d4e0ef; cursor: pointer; }
	.signal[data-severity=critical] summary { color: #ff9da5; }
	details p { margin: 6px 0; }
	.issue { color: #f4be82; }
	.notes { color: #cfddf0; margin-top: 12px; white-space: pre-line; display: -webkit-box; -webkit-line-clamp: 5; line-clamp: 5; -webkit-box-orient: vertical; overflow: hidden; }
	@container brain (max-width: 880px) {
		.grid-layout { grid-template-columns: minmax(0,1fr); gap: 12px; }
		.stack { display: contents; }
		.signals { order: -1; }
	}
	@container brain (max-width: 540px) {
		.card { padding: 14px; }
		.controls { gap: 6px; }
		.controls button { font-size: 12px; padding: 8px 5px; }
		.refresh { font-size: 0; gap: 0; padding: 6px; }
	}
</style>
