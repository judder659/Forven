<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getPaperRevalidation, retryPaperRevalidation,
		type PaperRevalidation, type PaperRevalidationOverview,
	} from '$lib/api/paper';
	import { createPoller } from '$lib/utils/polling';

	type Status = PaperRevalidation['status'];
	const names: Record<Status, string> = {
		queued: 'Queued', running: 'Running', retry: 'Waiting to retry', held: 'Needs review', passed: 'Passed',
	};
	const states = Object.keys(names) as Status[];
	const pageSize = 10;
	let snapshot: PaperRevalidationOverview | null = null;
	let error = '';
	let filter: Status | undefined;
	let expanded = false;
	let offset = 0;
	let busy = false;
	let revision = 0;
	let retrying = '';
	let retryMessage = '';
	let retryError = '';
	$: count = snapshot?.filtered_total ?? snapshot?.total ?? 0;

	async function refresh(status = filter, pageOffset = offset): Promise<void> {
		const mine = ++revision;
		busy = true;
		try {
			let next = await getPaperRevalidation(pageSize, pageOffset, status);
			if (mine !== revision) return;
			// A completed batch can remove the last page during a refresh.
			if (pageOffset && (next.filtered_total ?? next.total) <= pageOffset) {
				pageOffset = 0;
				next = await getPaperRevalidation(pageSize, 0, status);
				if (mine !== revision) return;
			}
			snapshot = next;
			filter = status;
			offset = pageOffset;
			error = '';
		} catch {
			if (mine === revision) error = 'Paper rechecks are unavailable. Check the connection and try again.';
		} finally {
			if (mine === revision) busy = false;
		}
	}

	async function retry(item: PaperRevalidation): Promise<void> {
		if (busy || retrying || item.status !== 'held' || !item.retry_token) return;
		const mine = ++revision;
		retrying = item.strategy_id;
		retryError = '';
		retryMessage = '';
		try {
			const response = await retryPaperRevalidation(item.strategy_id, item.retry_token);
			if (mine !== revision) return;
			if (response?.ok !== true || response.status !== 'queued') throw new Error('The queue did not confirm the request.');
			retryMessage = `Queued another paper check for ${item.strategy_id}.`;
		} catch (cause) {
			if (mine !== revision) return;
			retryError = `${item.strategy_id} — ${cause instanceof Error ? cause.message : 'Check the queue before trying again.'}`;
		} finally {
			if (mine === revision) {
				retrying = '';
				// Re-read even on a lost response. Never resubmit the mutation automatically.
				await refresh();
			}
		}
	}

	function choose(status: Status | undefined): void {
		if (expanded && filter === status) {
			expanded = false;
			return;
		}
		expanded = true;
		if (filter === status && !offset) return;
		filter = status;
		void refresh(status, 0);
	}

	onMount(() => {
		const poller = createPoller(() => { if (!busy && !retrying) return refresh(); }, 30_000);
		poller.start();
		return () => { revision++; poller.stop(); };
	});
</script>

<div id="paper-rechecks" class="scroll-mt-4">
{#if retryMessage}<p role="status" class="text-[12px] text-sc-ink2">{retryMessage}</p>{/if}
{#if retryError}<p role="alert" class="text-[12px] text-sc-ink">{retryError}</p>{/if}
{#if error}
	<div role="alert" class="flex flex-wrap gap-3 text-[12px] text-sc-ink2">
		{error}
		<button class="underline" type="button" disabled={busy} on:click={() => refresh()}>Retry rechecks</button>
	</div>
{:else if snapshot && snapshot.total > 0}
	<section aria-label="Paper rechecks" class="rounded-md border border-sc-line bg-sc-panel px-4 py-3 text-[12px] text-sc-ink2">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<div class="flex flex-wrap items-center gap-x-2">
				<h2 class="text-sm font-semibold text-sc-ink">Paper rechecks</h2>
				<span class="text-sc-ink3">Engine {snapshot.engine_version}</span>
			</div>
			<div class="flex gap-3">
				<button type="button" class="text-sc-accent underline" disabled={busy || !!retrying} on:click={() => choose(undefined)} aria-expanded={expanded && !filter}>
					{expanded && !filter ? 'Hide details' : `View all (${snapshot.total.toLocaleString()})`}
				</button>
				<button type="button" class="underline" disabled={busy || !!retrying} on:click={() => refresh()}>{busy ? 'Updating…' : 'Refresh rechecks'}</button>
			</div>
		</div>
		<p class="mt-1">After an engine update, new paper entries wait for the original settings to pass again. Open positions keep their exits. Live strategies require separate review.</p>
		<div class="mt-3 grid grid-cols-2 gap-1 sm:grid-cols-5">
			{#each states as status}
				<button type="button" disabled={busy || !!retrying} class="flex flex-wrap items-baseline justify-between gap-x-2 rounded border px-2 py-1.5 hover:bg-sc-raise {expanded && filter === status ? 'border-sc-accent bg-sc-panel2' : 'border-sc-line'}" aria-pressed={expanded && filter === status} on:click={() => choose(status)}>
					<span>{names[status]}</span>
					<span class="font-plex-mono text-[14px] font-medium text-sc-ink">{snapshot.counts[status].toLocaleString()}</span>
				</button>
			{/each}
		</div>
		{#if expanded}
			<div class="mt-3 flex flex-wrap items-center justify-between gap-2">
				<h3 class="font-medium text-sc-ink">{filter ? names[filter] : 'All paper rechecks'}</h3>
				<button type="button" class="underline" on:click={() => (expanded = false)}>Collapse</button>
			</div>
			{#if busy}
				<p class="py-2" role="status">Updating rechecks…</p>
			{:else}
				{#if snapshot.items.some(item => item.status === 'held' && item.retry_token)}
					<p class="mt-2">Review the reason and the saved settings before rechecking. A pass can resume paper entries. Probation still requires a separate review.</p>
				{/if}
				<ul class="mt-1 divide-y divide-sc-line">
					{#each snapshot.items as item (item.strategy_id)}
						<li class="grid gap-1 py-2 [overflow-wrap:anywhere] sm:grid-cols-[7rem_8rem_1fr]">
							<a class="font-plex-mono text-sc-accent underline" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}`}>{item.strategy_id}</a>
							<span>{names[item.status]}</span>
							<div>
								<p class="text-sc-ink">{item.message}</p>
								<p>{item.action}</p>
								{#if item.status === 'held' && item.retry_token}
									<button type="button" class="mt-1 text-sc-accent underline disabled:opacity-50"
										aria-label={`Recheck saved settings for ${item.strategy_id}`}
										disabled={!!retrying} on:click={() => retry(item)}>
										{retrying === item.strategy_id ? 'Queuing…' : 'Recheck saved settings'}
									</button>
								{/if}
								{#if !item.automatic_paused && item.next_attempt_at && Number.isFinite(Date.parse(item.next_attempt_at))}
									<span class="text-sc-ink3">Next attempt {new Date(item.next_attempt_at).toLocaleString()}</span>
								{/if}
							</div>
						</li>
					{:else}
						<li class="py-2">No strategies in this group.</li>
					{/each}
				</ul>
				{#if count > pageSize}
					<div class="mt-1 flex flex-wrap items-center justify-end gap-3 tabular-nums">
						<span>{offset + 1}–{Math.min(offset + pageSize, count)} of {count.toLocaleString()}</span>
						<button class="underline disabled:no-underline disabled:opacity-50" type="button" disabled={!!retrying || offset === 0} on:click={() => refresh(filter, offset - pageSize)}>Previous</button>
						<button class="underline disabled:no-underline disabled:opacity-50" type="button" disabled={!!retrying || offset + pageSize >= count} on:click={() => refresh(filter, offset + pageSize)}>Next</button>
					</div>
				{/if}
			{/if}
		{/if}
	</section>
{/if}
</div>
