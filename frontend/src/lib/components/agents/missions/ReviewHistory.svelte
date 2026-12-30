<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getReviewEvents, type ReviewEvents } from '$lib/api/researchReviews';
	import { accessDenied, label, timestamp } from './display';

	export let experimentId: string;
	export let version: number;
	export let onDenied: () => void;

	let expanded = false;
	let revision = '';
	let reading = false;
	let error = '';
	let generation = 0;
	let items: ReviewEvents['items'] = [];
	let cursor: string | null = null;

	$: if (revision !== experimentId + '/' + version) {
		revision = experimentId + '/' + version;
		generation++;
		items = [];
		cursor = null;
		error = '';
		reading = false;
	}
	$: if (expanded && !items.length && !reading && !error) void read();
	onDestroy(() => { generation++; });

	async function read() {
		const request = ++generation;
		reading = true;
		error = '';
		try {
			const page = await getReviewEvents(experimentId, cursor);
			if (request !== generation) return;
			if (page.experiment_id !== experimentId || page.version !== version || !page.items.length) {
				error = 'The review history changed. Refresh the review to read it.';
				return;
			}
			items = [...items, ...page.items];
			cursor = page.next_cursor;
		} catch (cause) {
			if (request !== generation) return;
			if (accessDenied(cause)) {
				items = [];
				error = 'Review history requires operator access.';
				onDenied();
				return;
			}
			error = 'Could not read review history.';
		} finally {
			if (request === generation) reading = false;
		}
	}
</script>

<details bind:open={expanded} class="min-w-0 text-xs">
	<summary class="cursor-pointer py-1 text-sc-accent">Review history</summary>
	<ol class="divide-y divide-sc-line" aria-label="Review events, newest first">
		{#each items as item, i (item.sequence)}
			<li class="grid min-w-0 gap-1 py-2">
				{#if item.review_id !== items[i - 1]?.review_id}
					<p class="break-all text-sc-ink3">Review · {item.review_id}</p>
				{/if}
				<p class="font-medium text-sc-ink">
					{item.action === 'create' ? 'Review requested' : label(item.action)} ·
					{item.actor === '@skeptic' ? 'Skeptic' : label(item.actor)} · {timestamp(item.created_at)}
				</p>
				{#if item.reason}<p class="break-words">{item.reason}</p>{/if}
			</li>
		{/each}
	</ol>
	{#if reading}
		<p role="status">Reading review history…</p>
	{:else if error}
		<p role="alert">{error}</p>
		<button type="button" class="min-h-10 text-sc-accent underline" on:click={read}>Retry history</button>
	{:else if cursor}
		<button type="button" class="min-h-10 text-sc-accent underline" on:click={read}>Show older review events</button>
	{/if}
</details>
