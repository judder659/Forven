<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { DeskMode } from '$lib/api/desk';
	import type { AttentionItem } from '$lib/utils/tradingDesk/attention';
	import type { PaperRevalidation } from '$lib/api/paper';

	export let mode: DeskMode;
	export let item: AttentionItem;

	const dispatch = createEventDispatcher<{ show: { strategyId: string; tab: 'why' } }>();
	const labels: Record<PaperRevalidation['status'], string> = {
		queued: 'Queued', running: 'Checking', retry: 'Retry pending', held: 'Needs review', passed: 'Checked',
	};
	const size = 8;
	let open = false;
	let query = '';
	let page = 0;
	let status = '';
	$: reviewId = `desk-engine-${mode}`;
	$: rows = item.affected ?? [];
	$: counts = rows.reduce<Record<string, number>>((tally, row) => {
		const key = row.recheck?.status ?? 'unknown';
		tally[key] = (tally[key] ?? 0) + 1;
		return tally;
	}, {});
	$: tracked = mode === 'paper' && (counts.unknown ?? 0) < rows.length;
	$: needle = query.trim().toLowerCase();
	$: filtered = rows.filter(row => (!tracked || !status || (row.recheck?.status ?? 'unknown') === status)
		&& (!needle || `${row.strategyId} ${row.label}`.toLowerCase().includes(needle)));
	$: current = Math.min(page, Math.max(0, Math.ceil(filtered.length / size) - 1));
	$: start = current * size;
	$: visible = filtered.slice(start, start + size);
</script>

<div class="flex min-w-0 gap-2.5" data-testid="desk-engine-hold">
	<span class="w-1 shrink-0 rounded-sm bg-[#e7b24a]"></span>
	<div class="min-w-0 flex-1">
		<div class="flex flex-wrap items-center gap-x-3 gap-y-2">
			<div class="flex-1 basis-96">
				<div class="text-[13px] font-semibold text-sc-ink">
					<span class="mr-1.5 font-plex-cond text-[10.5px] uppercase tracking-[0.08em] text-[#e7b24a]">Warning</span>{item.title}
				</div>
				<p class="text-xs leading-relaxed text-sc-ink2">{item.body}</p>
				{#if tracked}
					<div class="mt-1 flex flex-wrap gap-x-3 text-xs tabular-nums text-sc-ink2">
						{#each Object.entries(labels) as [key, label]}
							{#if counts[key]}<span>{label} <b class="text-sc-ink">{counts[key]}</b></span>{/if}
						{/each}
						{#if counts.unknown}<span>Awaiting status {counts.unknown}</span>{/if}
					</div>
				{/if}
			</div>
			<button class="terminal-button" type="button" aria-expanded={open} aria-controls={open ? reviewId : undefined}
				on:click={() => open = !open}>{open ? 'Hide strategies' : 'Review strategies'}</button>
		</div>
		{#if open}
			<div id={reviewId} class="mt-2 grid min-w-0 gap-2 border-t border-sc-line pt-2">
				<div class="flex flex-wrap items-center gap-2 text-xs">
					<input type="search" aria-label="Search affected strategies" placeholder="Search ID, name or market"
						class="terminal-input min-w-0 !py-1 text-xs sm:!w-64" bind:value={query} on:input={() => page = 0} />
					{#if tracked}
						<select aria-label="Filter validation status" class="terminal-input !w-auto !py-1 text-xs"
							bind:value={status} on:change={() => page = 0}>
							<option value="">All checks</option>
							{#each Object.entries(labels) as [key, label]}<option value={key}>{label}</option>{/each}
							<option value="unknown">Awaiting status</option>
						</select>
					{/if}
					<div class="ml-auto flex items-center gap-2">
						<span role="status" class="tabular-nums text-sc-ink2">{filtered.length ? `${start + 1}–${start + visible.length} of ${filtered.length}` : 'No matches'}</span>
						{#if filtered.length > size}
							<button class="terminal-button" type="button" aria-label="Previous page" disabled={!current} on:click={() => page = current - 1}>Previous</button>
							<button class="terminal-button" type="button" aria-label="Next page" disabled={start + size >= filtered.length} on:click={() => page = current + 1}>Next</button>
						{/if}
					</div>
				</div>
				<div class="grid min-w-0 gap-1 sm:grid-cols-2">
					{#each visible as row (row.strategyId)}
						<button type="button" data-testid="desk-engine-review" class="flex min-w-0 items-center gap-2 rounded border border-sc-line px-2 py-1.5 text-left text-xs hover:bg-sc-raise"
							on:click={() => dispatch('show', { strategyId: row.strategyId, tab: 'why' })}>
							<span class="min-w-0 flex-1">
								<span class="block truncate text-sc-ink2" title={row.label}><strong class="text-sc-ink">{row.strategyId}</strong> {row.label}</span>
								{#if row.recheck}
									<span class="block text-[11px] text-sc-ink2">{labels[row.recheck.status]} · {row.recheck.message}</span>
								{/if}
							</span>
							<span class="shrink-0 text-sc-accent">Why →</span>
						</button>
					{:else}
						<button class="terminal-button justify-self-start" type="button" on:click={() => { query = ''; status = ''; page = 0; }}>Clear filters</button>
					{/each}
				</div>
			</div>
		{/if}
	</div>
</div>
