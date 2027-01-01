<script lang="ts">
	import { onDestroy } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import {
		importHistoricalResearch, listHistoricalResearch, previewHistoricalResearch,
		type HistoricalPage, type HistoricalScope,
	} from '$lib/api/researchHistory';

	export let through = '';

	const kinds = { hypothesis: 'Hypothesis', artifact: 'Source artifact', memo: 'Verdict memo', backtest: 'Backtest' };
	const issues = {
		source_time: 'This reference predates the hypothesis.',
		registration_time: 'Strategy registration time could not be verified.',
		registration_link: 'The result and strategy could not be matched reliably.',
	};
	let expanded = false;
	let pending = false;
	let busy = false;
	let ticket = 0;
	let message = '';
	let notice = '';
	let next: string | null = null;
	let page: HistoricalPage | null = null;
	let confirmation: { scope: HistoricalScope; digest: string; count: number } | null = null;

	function clear() {
		ticket++;
		busy = false;
		next = page = confirmation = null;
		message = notice = '';
	}

	onDestroy(clear);

	function fail(error: unknown, saving = false) {
		clear();
		if (error instanceof ApiError && error.status === 409) {
			message = 'References changed. Start a new preview.';
		} else if (error instanceof ApiError && [401, 403, 503].includes(error.status)) {
			message = 'Historical references are unavailable. Check operator access and paper mode.';
		} else {
			message = saving ? 'Save unconfirmed. Preview again to see which references still need saving.'
				: 'Could not read historical references. Try again.';
		}
	}

	async function load(preview: boolean, cursor?: string) {
		if (busy) return;
		clear();
		const current = ticket;
		const scope = { cursor, as_of: through ? through + 'T23:59:59.999999Z' : undefined };
		busy = true;
		pending = preview;
		try {
			if (preview) {
				const result = await previewHistoricalResearch(scope);
				if (current !== ticket) return;
				page = result;
				if (result.items.length) {
					confirmation = { scope, digest: result.preview_digest, count: result.items.length };
				}
			} else {
				const result = await listHistoricalResearch(scope);
				if (current !== ticket) return;
				page = result;
			}
			next = page.next_cursor;
			busy = false;
		} catch (error) {
			if (current === ticket) fail(error);
		}
	}

	async function save() {
		if (busy || !confirmation) return;
		const current = ticket;
		const { scope, digest, count } = confirmation;
		confirmation = page = null;
		busy = true;
		try {
			const result = await importHistoricalResearch(scope, digest);
			if (current !== ticket) return;
			if (result.saved !== count) throw new Error('Unexpected receipt');
			notice = `Saved ${count} historical reference${count === 1 ? '' : 's'}.`;
			busy = false;
		} catch (error) {
			if (current === ticket) fail(error, true);
		}
	}
</script>

<section aria-label="Historical references" class="terminal-card grid min-w-0 gap-3 p-4 text-sm">
	<button type="button" class="terminal-button min-h-10 justify-self-start" aria-expanded={expanded}
		on:click={() => { clear(); expanded = !expanded; }}>
		Historical references
	</button>
	{#if expanded}
		<p>Keep a private list of earlier work. These unreviewed references cannot establish a prior prediction or guide agents. Only the date filter applies here.</p>
		{#if through}
			<p>Preview covers sources through {through} UTC. Clear the date filter to see references saved today.</p>
		{/if}
		<div class="flex flex-wrap gap-2">
			<button type="button" class="terminal-button min-h-10" disabled={busy} on:click={() => void load(true)}>Preview historical references</button>
			<button type="button" class="terminal-button min-h-10" disabled={busy} on:click={() => void load(false)}>Saved references</button>
		</div>
		{#if busy}<p role="status">Checking references…</p>{/if}
		{#if message}<p role="alert">{message}</p>{/if}
		{#if notice}<p role="status">{notice}</p>{/if}
		{#if page}
			{#if page.items.length}
				<p role="status">{pending ? 'Review these references before saving this page.' : 'Previously saved references'}</p>
				<ul class="min-w-0 divide-y divide-sc-line">
					{#each page.items as row (row.id)}
						<li class="grid min-w-0 gap-1 py-2">
							<div class="flex flex-wrap gap-x-3">
								<strong class="text-sc-ink">{kinds[row.kind]}</strong>
								<span>{[row.hypothesis, row.artifact, row.strategy].filter(Boolean).join(' · ')}</span>
								<code class="text-xs">Ref {row.id.slice(0, 12)}</code>
							</div>
							{#if row.issue}<p>Unresolved link. {issues[row.issue]}</p>{/if}
						</li>
					{/each}
				</ul>
			{:else}
				<p role="status">{pending ? 'No new references to save.' : 'No saved references available.'}</p>
			{/if}
		{/if}
		{#if !busy && (confirmation || next)}
			<div class="flex flex-wrap gap-2">
				{#if confirmation}
					<button type="button" class="terminal-button-primary min-h-10" on:click={() => void save()}>Save references</button>
				{/if}
				{#if next}
					<button type="button" class="terminal-button min-h-10" on:click={() => next && void load(pending, next)}>Next references</button>
				{/if}
			</div>
		{/if}
	{/if}
</section>
