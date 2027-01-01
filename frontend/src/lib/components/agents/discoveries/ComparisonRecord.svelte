<script lang="ts">
	import type { ResearchFinding } from '$lib/api/researchFindings';
	import { discoveriesHref, label, missionHref, sourceLabel, timestamp } from '../missions/display';

	export let item: ResearchFinding;
	export let view: 'history' | 'preview' | 'detail' | 'related';
	export let missionId: string | null;
	export let through = '';
</script>

<article class="grid min-w-0 gap-2 p-4" data-testid="comparison-record">
	<div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-sc-ink3">
		<span class="rounded-full border border-sc-line2 bg-sc-raise px-2 py-0.5 text-sc-ink">{label(item.conclusion)}</span>
		<span>{item.subject === 'setting' ? 'Settings replay' : 'Strategy'} · {sourceLabel(item.source)}</span>
		<span>Measured {timestamp(item.measured_at)} · Version {item.version}</span>
		{#if item.correction_reason}
			<span class="text-[#e7b24a]">Flagged for correction · {label(item.correction_reason)}</span>
		{/if}
		{#if view === 'preview'}<span class="text-sc-accent">{item.previous_id ? 'Updated version' : 'New result'}</span>{/if}
	</div>
	<h3 class="max-w-[85ch] text-[14px] font-semibold text-sc-ink">
		<span class="mr-1 text-xs font-normal text-sc-ink3">Claim tested</span>
		<span>{item.claim}</span>
	</h3>
	<p class="max-w-[96ch]">{item.summary}</p>
	{#if view === 'detail' || view === 'related'}
		<dl class="my-1 grid min-w-0 gap-x-4 gap-y-1 text-sc-ink2 sm:grid-cols-[auto_minmax(0,1fr)]">
			<dt class="text-sc-ink3">Control</dt><dd>{item.control}</dd>
			<dt class="text-sc-ink3">Scope</dt><dd>{item.scope}</dd>
			<dt class="text-sc-ink3">Review</dt>
			<dd>{label(item.review_state)}{#if item.review_id} · Version {item.review_version}{/if}</dd>
		</dl>
		{#if item.limitations.length}
			<h4 class="font-medium text-sc-ink">Limits of this comparison</h4>
			<ul class="grid list-disc gap-1 pl-5">
				{#each item.limitations as limitation}<li>{limitation}</li>{/each}
			</ul>
		{/if}
		{#if item.holds.length}
			<div class="my-1 grid gap-1 border-l-2 border-[#e7b24a] pl-3">
				<h4 class="font-medium text-sc-ink">Why this stays in history</h4>
				{#each item.holds as reason}<p>{reason}</p>{/each}
			</div>
		{/if}
		<details class="min-w-0 rounded-md border border-sc-line p-3 text-xs">
			<summary class="cursor-pointer text-sc-ink">Evidence and versions</summary>
			<dl class="mt-3 grid gap-x-4 gap-y-1 sm:grid-cols-[auto_minmax(0,1fr)]">
				<dt>Record</dt><dd class="font-plex-mono">{item.id}</dd>
				{#if item.previous_id}
					<dt>Previous record</dt><dd class="font-plex-mono">{item.previous_id}</dd>
				{/if}
				<dt>Mission</dt><dd class="font-plex-mono">{item.mission_id}</dd>
				<dt>Experiment · Revision {item.revision}</dt><dd class="font-plex-mono">{item.experiment_id}</dd>
				{#if item.review_id}
					<dt>Review</dt><dd class="font-plex-mono">{item.review_id}</dd>
				{/if}
				<dt>Evidence IDs</dt><dd><ul class="font-plex-mono">
					{#each item.evidence_ids as id}<li>{id}</li>{/each}
				</ul></dd>
			</dl>
		</details>
	{:else if view === 'preview'}
		<p><span class="text-sc-ink3">Control</span> · {item.control}</p>
		<p class="text-xs text-sc-ink3">{item.scope}</p>
	{/if}
	<div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
		{#if view === 'history' || view === 'related'}
			<a class="py-1 text-sc-accent underline"
				href={discoveriesHref(missionId, item.id) + (through ? '&savedThrough=' + encodeURIComponent(through) : '')}>
				{view === 'related' ? 'View related result' : 'View details'}
			</a>
		{/if}
		<a class="py-1 text-sc-accent underline" href={missionHref(item.mission_id)}>Open mission</a>
		{#if view === 'history' || view === 'preview'}
			<span class="text-sc-ink3">Revision {item.revision} · {item.evidence_ids.length} evidence records</span>
		{/if}
	</div>
</article>
