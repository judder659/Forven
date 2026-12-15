<script lang="ts">
	import { onMount } from 'svelte';
	import { getBotMemory, type BotMemoryEntry } from '$lib/api/bot_factory';

	export let botId: string;

	let memoryEntries: BotMemoryEntry[] = [];
	let query = '';
	let submitted = '';
	let loading = true;
	let error = '';
	let request: AbortController | null = null;

	function formatTime(ts: string | null): string {
		return ts ? new Date(ts).toLocaleString() : '';
	}

	async function search() {
		request?.abort();
		const ctrl = new AbortController();
		request = ctrl;
		submitted = query.trim();
		loading = true;
		error = '';
		try {
			const results = await getBotMemory(botId, 50, submitted, ctrl.signal);
			if (!ctrl.signal.aborted) memoryEntries = results;
		} catch (e) {
			if (!ctrl.signal.aborted) error = e instanceof Error ? e.message : 'Could not load bot memory.';
		} finally {
			if (!ctrl.signal.aborted) loading = false;
		}
	}

	onMount(() => {
		void search();
		return () => request?.abort();
	});
</script>

<form on:submit|preventDefault={search} class="flex flex-wrap items-end gap-2 p-4">
	<label class="min-w-0 flex-1 basis-48 text-xs text-sc-ink2">
		Search this bot’s memory
		<input class="terminal-input mt-1 w-full" type="search" maxlength="256" bind:value={query}
			placeholder="Match all words" />
	</label>
	<button class="terminal-button">Search</button>
	{#if submitted || query}
		<button type="button" class="terminal-button" on:click={() => { query = ''; void search(); }}>Clear</button>
	{/if}
</form>

{#if loading}
	<p role="status" class="p-4 text-sm text-sc-ink2">Loading memory…</p>
{:else if error}
	<p role="alert" class="p-4 text-sm text-red-400">{error} <button class="underline" on:click={search}>Retry</button></p>
{:else if !memoryEntries.length}
	<p role="status" class="p-6 text-sm text-sc-ink2 [overflow-wrap:anywhere]">
		{#if submitted}No notes match “{submitted}”. Try fewer words or clear the search.
		{:else}No memories yet. The bot records observations and trade outcomes as it runs.{/if}
	</p>
{:else}
	<p role="status" class="px-4 text-xs text-sc-ink3 [overflow-wrap:anywhere]">
		{#if submitted}Showing up to 50 matches for “{submitted}” across all notes.
		{:else}Showing the latest {memoryEntries.length} notes.{/if}
	</p>
	<div class="divide-y divide-sc-line">
		{#each memoryEntries as entry}
			{@const meta = entry.metadata || {}}
			{@const entryType = (meta.type as string) || 'memory'}
			<div class="p-4">
				<div class="flex flex-wrap items-center justify-between gap-2">
					<div class="flex flex-wrap items-center gap-2">
						<span
							class="px-1.5 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em]
								{entryType === 'trade_outcome' && meta.outcome === 'win' ? 'border border-emerald-900 bg-emerald-500/10 text-emerald-400' : ''}
								{entryType === 'trade_outcome' && meta.outcome === 'loss' ? 'border border-red-900 bg-red-500/10 text-red-400' : ''}
								{entryType === 'trade_outcome' && meta.outcome === 'flat' ? 'border border-sc-line2 text-sc-ink2' : ''}
								{entryType === 'trade_entry' ? 'border border-sc-line2 text-sc-ink2' : ''}
								{entryType === 'observation' ? 'border border-yellow-900 bg-yellow-500/10 text-yellow-400' : ''}
								{entryType === 'trade_exit' ? 'border border-sc-line2 text-sc-ink2' : ''}
								{entryType === 'memory' ? 'border border-sc-line2 text-sc-ink2' : ''}"
						>{entryType.replace('_', ' ')}</span>
						{#if meta.ticker}
							<span class="text-xs text-sc-ink2">{meta.ticker}</span>
						{/if}
						{#if entryType === 'trade_outcome' && typeof meta.pnl === 'number'}
							<span class="text-xs font-medium {meta.pnl >= 0 ? 'text-emerald-400' : 'text-red-400'}">
								{meta.pnl >= 0 ? '+' : ''}${meta.pnl.toFixed(2)}
								{#if typeof meta.pnl_pct === 'number'}
									({meta.pnl_pct >= 0 ? '+' : ''}{meta.pnl_pct.toFixed(2)}%)
								{/if}
							</span>
						{/if}
					</div>
					<span class="text-xs text-sc-ink3">{formatTime((meta.timestamp as string) || null)}</span>
				</div>
				<p class="mt-2 text-sm text-sc-ink2 leading-relaxed [overflow-wrap:anywhere]">{entry.text}</p>
			</div>
		{/each}
	</div>
{/if}
