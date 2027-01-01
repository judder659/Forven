<script lang="ts">
	// One data job: status in words, what it works on, progress with an ETA,
	// the error in plain language, and Cancel / Retry.
	import { createEventDispatcher } from 'svelte';
	import { asRecord } from '$lib/api/core';
	import { cancelJob, retryJob } from '$lib/api/dataManager';
	import type { DataJob } from '$lib/api/dataManagerTypes';
	import { clock } from '$lib/stores/dataManager';
	import { runAction } from './actions';
	import {
		errorText,
		formatCount,
		formatDuration,
		formatRelative,
		formatUtc,
		JOB_STATUS_LABEL,
		jobEtaSeconds,
		jobKindLabel,
		jobSeriesText,
		jobStatusClass,
		originLabel,
		plural,
		progressFraction,
		progressText,
	} from './format';

	export let job: DataJob;

	type ReclaimResult = {
		kind?: string;
		moved?: number;
		rows_pruned?: number;
		failed?: Array<{ id: string; error: string }>;
	};

	const dispatch = createEventDispatcher<{ changed: DataJob }>();
	let busy = false;

	$: running = job.status === 'running';
	$: active = running || job.status === 'queued';
	$: fraction = progressFraction(job.progress);
	$: eta = jobEtaSeconds(job, $clock);
	$: when = running ? job.started_at : job.status === 'queued' ? job.created_at : job.finished_at ?? job.updated_at;
	$: whenWord = running ? 'started' : job.status === 'queued' ? 'queued' : 'finished';
	$: series = jobSeriesText(job);
	$: tick = job.routine && job.result && typeof job.result === 'object' ? (job.result as Record<string, number>) : null;
	$: reclaim = job.kind === 'reclaim' && job.result && typeof job.result === 'object' ? (job.result as ReclaimResult) : null;
	$: reclaimFailures = Array.isArray(reclaim?.failed) ? reclaim.failed : [];
	$: reclaimProgress = reclaim?.kind === 'revisions'
		? `${plural(reclaim.rows_pruned ?? 0, 'revision')} pruned`
		: `${plural(reclaim?.moved ?? 0, 'item')} moved`;
	$: history = job.kind === 'history_extend' && job.status === 'succeeded' ? asRecord(job.result) : null;
	$: historyFailures = Object.entries(asRecord(history?.symbols) ?? {}).flatMap(([symbol, stats]) =>
		Object.entries(asRecord(stats) ?? {}).flatMap(([key, message]) =>
			key.endsWith('_error') && typeof message === 'string'
				? [{ symbol, stream: key.slice(0, -'_error'.length), message }]
				: [],
		),
	);
	$: historyErrorCount = typeof history?.errors === 'number' ? history.errors : historyFailures.length;
	$: finishedWithErrors = reclaimFailures.length > 0 || historyErrorCount > 0;
	$: statusLabel = finishedWithErrors ? 'Finished with errors' : JOB_STATUS_LABEL[job.status] ?? job.status;
	$: statusClass = finishedWithErrors ? 'border-amber-900 text-amber-400' : jobStatusClass(job.status);

	async function cancel() {
		busy = true;
		const next = await runAction('Cancelling the job', () => cancelJob(job.id), {
			success: (j) => {
				if (j.status === 'cancelled') return `Cancelled “${j.title}”`;
				if (j.status === 'running' || j.status === 'queued') return `Asked “${j.title}” to stop at its next checkpoint`;
				return `“${j.title}” already finished`;
			},
		});
		busy = false;
		if (next) dispatch('changed', next);
	}

	async function retry() {
		busy = true;
		const next = await runAction('Retrying the job', () => retryJob(job.id), { success: (j) => `Queued “${j.title}” again` });
		busy = false;
		if (next) dispatch('changed', next);
	}
</script>

<div class="border-b border-sc-line px-3 py-2 last:border-b-0" data-testid="job-row">
	<div class="flex items-start gap-2">
		<div class="min-w-0 flex-1">
			<div class="flex min-w-0 items-center gap-2">
				<span class="shrink-0 border px-1 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {statusClass}">{statusLabel}</span>
				<span class="truncate text-[12px] text-sc-ink" title={job.title}>{job.title}</span>
			</div>
			<div class="mt-0.5 flex flex-wrap gap-x-1.5 text-[10px] text-sc-ink3">
				<span>{jobKindLabel(job.kind)}</span>
				<span aria-hidden="true">·</span>
				<span>{originLabel(job.origin)}</span>
				{#if series && !job.title.includes(series.split(' ')[0])}<span aria-hidden="true">·</span><span class="font-mono">{series}</span>{/if}
				{#if when}<span aria-hidden="true">·</span><span title={formatUtc(when, { seconds: true })}>{whenWord} {formatRelative(when, $clock)}</span>{/if}
				{#if job.attempts > 1}<span aria-hidden="true">·</span><span>attempt {job.attempts}</span>{/if}
			</div>
		</div>
		<div class="flex shrink-0 gap-1">
			{#if active}
				<button type="button" on:click={cancel} disabled={busy || job.cancel_requested}
					class="rounded-md border border-sc-line2 px-2 py-0.5 text-[12px] text-sc-ink2 hover:border-red-500 hover:text-red-400 disabled:opacity-40"
					aria-label={`Cancel ${job.title}`}>{job.cancel_requested ? 'Stopping…' : 'Cancel'}</button>
			{:else if job.retryable}
				<button type="button" on:click={retry} disabled={busy}
					class="rounded-md border border-sc-line2 px-2 py-0.5 text-[12px] text-sc-ink2 hover:border-sc-ink hover:text-sc-ink disabled:opacity-40"
					aria-label={`Retry ${job.title}`}>Retry</button>
			{/if}
		</div>
	</div>

	{#if running}
		<div class="mt-1.5">
			<div class="h-1 w-full bg-sc-raise" role="progressbar" aria-label={`${job.title} progress`}
				aria-valuemin="0" aria-valuemax="100" aria-valuenow={fraction == null ? undefined : Math.round(fraction * 100)}>
				{#if fraction == null}
					<div class="h-full w-1/3 animate-pulse bg-sky-500/60"></div>
				{:else}
					<div class="h-full bg-sky-400 transition-[width] duration-500" style="width: {Math.max(2, fraction * 100)}%"></div>
				{/if}
			</div>
			<div class="mt-1 flex flex-wrap justify-between gap-x-2 text-[10px] text-sc-ink2">
				<span class="font-mono tabular-nums">{progressText(job.progress) || 'Working…'}</span>
				{#if eta != null}<span>about {formatDuration(eta)} left</span>{/if}
			</div>
		</div>
	{/if}
	{#if job.message && active}<div class="mt-1 truncate text-[10px] text-sc-ink3" title={job.message}>{job.message}</div>{/if}
	{#if tick}
		<div class="mt-1 font-mono text-[10px] tabular-nums text-sc-ink2">
			refreshed {formatCount(tick.refreshed)} · +{formatCount(tick.bars_added)} bars{#if tick.failed} · <span class="text-amber-400">{tick.failed} failed</span>{/if}{#if tick.deferred} · {formatCount(tick.deferred)} deferred{/if}
		</div>
	{/if}
	{#if reclaimFailures.length}
		<details class="mt-1 text-[11px]">
			<summary class="cursor-pointer text-amber-400">{plural(reclaimFailures.length, 'item')} failed · {reclaimProgress}</summary>
			<ul class="ml-4 list-disc break-all text-sc-ink3">
				{#each reclaimFailures as failure}
					<li>{failure.id} · {failure.error}</li>
				{/each}
			</ul>
		</details>
	{/if}
	{#if historyErrorCount > 0}
		<details class="mt-1 text-[11px]">
			<summary class="cursor-pointer text-amber-400">{plural(historyErrorCount, 'history error')}</summary>
			<ul class="ml-4 list-disc break-words text-sc-ink3">
				{#each historyFailures as failure}
					<li>{failure.symbol} · {failure.stream} · {failure.message}</li>
				{/each}
			</ul>
		</details>
	{/if}
	{#if job.error}
		<div class="mt-1 text-[11px] {job.status === 'interrupted' ? 'text-amber-400' : 'text-red-400'}" title={job.error.message}>
			{errorText(job.error.code)}{#if job.error.message && job.error.code !== 'cancelled'}<span class="text-sc-ink3">{' '}· {job.error.message}</span>{/if}
		</div>
	{/if}
</div>
