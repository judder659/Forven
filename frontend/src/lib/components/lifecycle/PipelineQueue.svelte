<script lang="ts">
	import { onMount } from 'svelte';
	import { getPipelineInventory, type PipelineActivity } from '$lib/api/lifecycle';
	import { createRealtimeRefresh } from '$lib/utils/realtime';

	let data: PipelineActivity | null = null;
	let loading = false;
	let error = '';
	let disposed = false;
	const labels = {
		queued: 'Queued', running: 'Running', collecting: 'Awaiting collection', blocked: 'Blocked', unassigned: 'No active run',
	} as const;
	const states = Object.keys(labels) as Array<keyof typeof labels>;
	const workerState = { recent: 'Recent', stale: 'Out of date', missing: 'No sample', unavailable: 'Unavailable' };

	function asTime(iso: string): string {
		return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
	}

	async function refresh(): Promise<void> {
		if (loading || disposed) return;
		loading = true;
		try {
			const snapshot = await getPipelineInventory();
			if (disposed) return;
			if (!snapshot?.ok || !snapshot.workers || !snapshot.workflows) throw new Error('Queue status is unavailable.');
			data = snapshot;
			error = '';
		} catch (cause) {
			if (!disposed) error = cause instanceof Error ? cause.message : 'Queue status is unavailable.';
		} finally {
			if (!disposed) loading = false;
		}
	}

	// The scheduler heartbeat and collection of completed results are not
	// guaranteed to emit websocket events. Keep checking while this tab is visible.
	const refreshes = createRealtimeRefresh(refresh, {
		seeded: true, fallbackMs: 20_000, pollWhenWsOfflineOnly: false, wsDebounceMs: 2000,
	});
	onMount(() => {
		void refresh();
		refreshes.start();
		return () => { disposed = true; refreshes.stop(); };
	});
</script>

<section class="grid min-w-0 gap-3 rounded-md border border-sc-line bg-sc-panel px-4 py-3" aria-label="Validation queue" data-testid="pipeline-queue">
	<div class="flex flex-wrap items-baseline justify-between gap-2">
		<h2 class="text-[14px] font-semibold text-sc-ink">Validation queue</h2>
		<div class="flex flex-wrap items-center gap-3 text-xs text-sc-ink3">
			{#if data}<span>{error ? 'Last known' : 'Updated'} {asTime(data.generated_at)}</span>{/if}
			<button type="button" class="text-sc-ink2 underline underline-offset-2 hover:text-sc-ink" disabled={loading} on:click={refresh}>{error ? 'Retry' : 'Refresh'}</button>
		</div>
	</div>
	{#if error}
		<div role="alert" class="text-xs text-sc-ink2">Queue unavailable. {error} <a class="underline" href="/diagnostics">Open Diagnostics</a></div>
	{:else if !data}
		<p class="animate-pulse text-xs text-sc-ink3">Checking validation jobs and scheduler…</p>
	{/if}
	{#if data}
		{@const workers = data.workers}
		{@const wait = data.largest_wait}
		<dl class="grid grid-cols-2 gap-x-3 gap-y-4 sm:grid-cols-3 xl:grid-cols-6">
			{#each states as key}
				<div class="min-w-0">
					<dt class="text-[12px] text-sc-ink3">{labels[key]}</dt>
					<dd class="mt-0.5 text-xl font-semibold tabular-nums text-sc-ink">{data.workflows[key]}</dd>
				</div>
			{/each}
			<div class="min-w-0" data-testid="pipeline-workers">
				<dt class="text-[12px] text-sc-ink3">Active workers</dt>
				<dd class="mt-0.5 text-xl font-semibold tabular-nums text-sc-ink">
					{#if !error && workers.state === 'recent' && workers.active !== null}
						{workers.active}
					{:else}
						<span class="text-xs font-medium text-sc-ink2">{error ? 'Unavailable' : workerState[workers.state]}</span>
					{/if}
				</dd>
			</div>
		</dl>
		{#if !error && (wait || workers.state !== 'recent' || data.workflows.unassigned > 0)}
			<div class="flex flex-wrap gap-x-4 gap-y-1 border-t border-sc-line pt-2.5 text-xs text-sc-ink2">
				{#if wait}
					<span>Largest wait · <strong class="font-medium text-sc-ink">{wait.count} {wait.status}</strong> at {(wait.step || wait.stage).replaceAll('_', ' ')}</span>
				{/if}
				{#if workers.state !== 'recent'}
					<span>Scheduler activity unconfirmed{workers.checked_at ? ` since ${asTime(workers.checked_at)}` : ''}. <a class="underline" href="/diagnostics">Check Diagnostics</a></span>
				{:else if data.workflows.unassigned > 0}
					<span>Review strategies with no active run before restarting validation.</span>
				{/if}
			</div>
		{/if}
	{/if}
</section>
