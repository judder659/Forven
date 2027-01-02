<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getObservedSignals, type PoolSnapshot, type SignalPage } from '$lib/api/pool';
	import { receiptLink, stamp } from './display';
	import { reasonText, pct } from './poolDisplay';

	export let week: PoolSnapshot['week'];
	export let scope: string;
	let frozen: PoolSnapshot['week'] | null = null;
	let page: SignalPage | null = null;
	let search = '';
	let applied = '';
	let category = '';
	let request = 0;
	let busy = false;
	let failed = false;
	const button = 'min-h-9 rounded border border-sc-line px-2.5 text-sc-accent hover:bg-sc-line disabled:opacity-40';
	onDestroy(() => { request++; });

	function close() {
		request++;
		frozen = page = null;
		search = applied = category = '';
		busy = failed = false;
	}

	function start() {
		close();
		frozen = week;
		void load(0);
	}

	async function load(offset: number) {
		const window = frozen;
		if (!window) return;
		const id = ++request;
		busy = true;
		page = null;
		failed = false;
		if (!offset) applied = search.trim();
		try {
			const data = await getObservedSignals(scope, window, category, applied, offset);
			if (id !== request) return;
			if (data.activation_allowed !== false || data.scope_id !== scope || data.version !== window.version ||
				data.to_ms !== window.to_ms || data.group !== (category || null) || data.offset !== offset ||
				data.limit !== 8 || !Number.isSafeInteger(data.total) || data.total < 0 ||
				!Array.isArray(data.rows) || data.rows.length !== Math.min(8, Math.max(0, data.total-offset)) ||
				data.rows.some(row => !row.id || row.at_ms < window.from_ms || row.at_ms > window.to_ms ||
					(category && category !== row.group))) throw Error('Signal window changed');
			page = data;
		} catch {
			if (id === request) failed = true;
		} finally {
			if (id === request) busy = false;
		}
	}
</script>

{#if frozen}
	<section data-testid="signal-history" aria-label="Observed signal history" class="grid min-w-0 gap-2 border-t border-sc-line pt-3">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h4 class="font-semibold text-sc-ink">Signal history</h4>
			<button type="button" class={button} on:click={close}>Close history</button>
		</div>
		<p class="text-xs">Seven days through {stamp(frozen.to_ms)}. Repeated scans count once per strategy version. A fill takes precedence.</p>
		<form class="grid min-w-0 gap-2" on:submit|preventDefault={() => load(0)}>
			<label class="grid min-w-0 gap-1">Outcome
				<select class="min-h-9 min-w-0 rounded border border-sc-line bg-sc-panel2 px-2" bind:value={category}
					on:change={(event) => { category = event.currentTarget.value; void load(0); }}>
					<option value="">All outcomes</option>
					{#each Object.entries(frozen.groups) as [key, count]}
						<option value={key}>{reasonText(key)} ({count})</option>
					{/each}
				</select>
			</label>
			<div class="flex min-w-0 gap-1.5">
				<input aria-label="Search strategy, market or reason" class="min-w-0 flex-1 rounded border border-sc-line bg-sc-panel2 px-2" bind:value={search} placeholder="Strategy, market, reason" maxlength="80" />
				<button class={button} type="submit">Filter</button>
			</div>
		</form>
		{#if busy}<p role="status">Loading observations…</p>
		{:else if failed}
			<p role="alert" class="text-amber-300">This observation window changed or is unavailable. Refresh to see the latest receipts.</p>
			<button class={button} type="button" on:click={start}>Refresh history</button>
		{:else if page}
			<p role="status">{#if page.total === 1}1 matching signal{:else if page.total}{page.offset+1}–{page.offset+page.rows.length} of {page.total} signals{:else}No matching signals{/if}{applied ? ' · “' + applied + '”' : ''}</p>
			{#each page.rows as row (row.id)}
				<a href={receiptLink(row.id)} class="grid min-w-0 gap-1 break-words rounded border border-sc-line bg-sc-panel2 p-2 hover:border-sc-accent">
					<span class="flex flex-wrap justify-between gap-x-2 text-sc-ink">
						<strong>{row.strategy} · {row.asset} {row.timeframe ?? ''}</strong>
						<span>{row.side} · {row.stage}</span>
					</span>
					<span class="text-sc-accent">{reasonText(row.reason || row.outcome)} →</span>
					<span class="text-xs">{row.family} · {stamp(row.at_ms)} · {row.polls} {row.polls === 1 ? 'scan' : 'scans'}</span>
				</a>
			{/each}
			{#if page.total > page.limit}
				<div class="flex flex-wrap justify-between gap-1">
					<button type="button" class={button} disabled={!page.offset} on:click={() => page && load(page.offset-page.limit)}>Previous</button>
					<button type="button" class={button} disabled={page.offset+page.limit >= page.total} on:click={() => page && load(page.offset+page.limit)}>Next</button>
				</div>
			{/if}
		{/if}
	</section>
{:else if week.signals}
	{#if week.observed_fill_rate != null}<p class="text-xs">Filled in observed scans · {pct(week.observed_fill_rate)}</p>{/if}
	<button class={button} type="button" on:click={start}>{week.signals === 1 ? 'Review 1 signal' : 'Review all '+week.signals+' signals'}</button>
{/if}
