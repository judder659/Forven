<script lang="ts">
	import type { BrainActivityRow } from '$lib/api/brain';
	import { shortDateTime } from '$lib/utils/forge/time';

	export let activity: BrainActivityRow[];
	let query = '';
	let expanded = false;
	$: needle = query.trim().toLowerCase();
	$: rows = needle ? activity.filter(row => [row.message, row.level, row.source].some(value => value?.toLowerCase().includes(needle))) : activity;
</script>

<section aria-label="Recent Brain activity">
	<header>
		<h2>Recent activity</h2>
		{#if activity.length || query}
			<input type="search" placeholder="Find an event" aria-label="Search recent activity" bind:value={query} />
		{/if}
	</header>
	{#each rows.slice(0, expanded || needle ? rows.length : 5) as row (row.id)}
		<div class="event">
			<span class="level" data-level={row.level.toLowerCase()}>{row.level}</span>
			{#if row.message.length > 200 && !needle}
				<details><summary>{row.message.slice(0, 165)}…</summary><p>{row.message}</p></details>
			{:else}
				<p>{row.message}</p>
			{/if}
			<time title={row.source || 'Brain'}>{shortDateTime(row.created_at)}</time>
		</div>
	{:else}
		<p class="pb-3">{needle ? 'No matching events.' : 'No activity recorded yet.'}</p>
	{/each}
	{#if !needle && rows.length > 5}
		<button type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>
			{expanded ? 'Show fewer events' : 'All ' + rows.length + ' recent events'}
		</button>
	{/if}
</section>

<style>
	section { border: 1px solid #253146; border-radius: 14px; background: #101824; min-width: 0; padding: 16px 20px 8px; }
	header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
	h2 { color: #e9f1fe; font-weight: 600; font-size: 16px; }
	input { width: 200px; max-width: 100%; padding: 7px 10px; border: 1px solid #2b3b53; border-radius: 8px; color: #e9f1fe; background: #0c1420; }
	.event { display: grid; grid-template-columns: 66px minmax(0,1fr) auto; gap: 12px; padding: 12px 0; align-items: baseline; border-top: 1px solid #253146; color: #d4dfef; }
	summary, button { color: #8dbfff; cursor: pointer; }
	details p { margin-top: 8px; }
	p { white-space: pre-wrap; }
	button { display: block; margin: 6px auto; }
	.level, time { color: #a4b5cc; font-size: 12px; }
	.level { text-transform: capitalize; }
	.level:is([data-level=warning],[data-level=warn]) { color: #efbc77; }
	.level:is([data-level=error],[data-level=critical]) { color: #ff99a6; }
	@container brain (max-width: 540px) {
		section { padding: 14px 14px 6px; }
		.event { grid-template-columns: 1fr auto; gap: 6px; }
		.event > :is(p,details) { grid-area: 2/1/3/-1; }
	}
</style>
