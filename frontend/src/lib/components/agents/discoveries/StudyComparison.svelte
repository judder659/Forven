<script lang="ts">
	import type { FindingComparison } from '$lib/api/researchFindings';
	import { count, label, timestamp } from '../missions/display';
	import ComparisonRecord from './ComparisonRecord.svelte';

	export let comparison: FindingComparison;
	export let through: string;

	// An agreement may be two studies that both contradicted the claim.
	const relationship = {
		supports: 'Same conclusion',
		contradicts: 'Opposite conclusions',
		inconclusive: 'Inconclusive comparison',
		different_scope: 'Different scope',
	};
	let index = 0;
	$: example = comparison.related[index];
</script>

<section aria-label="Study comparison" class="grid min-w-0 gap-3">
	<div class="terminal-card grid min-w-0 gap-2 p-4">
		<div class="flex flex-wrap items-center gap-x-4 gap-y-1">
			<h3 class="font-semibold text-sc-ink">Study comparison</h3>
			{#if comparison.conflict}<span class="font-medium text-[#e7b24a]">Conflicting results</span>{/if}
			<span>{count(comparison.study_count)} {comparison.study_count === 1 ? 'study' : 'studies'} in scope</span>
			<span>{count(comparison.input_count)} distinct input {comparison.input_count === 1 ? 'set' : 'sets'}</span>
		</div>
		<p>{comparison.explanation}</p>
		<details class="rounded-md border border-sc-line p-3">
			<summary class="cursor-pointer font-medium text-sc-ink">Review coverage by outcome</summary>
			<dl class="mt-2 grid gap-2 sm:grid-cols-3">
				{#each comparison.coverage as row (row.outcome)}
					<div>
						<dt class="text-sc-ink">{label(row.outcome)}</dt>
						<dd>{row.studies
							? count(row.reviewed) + ' of ' + count(row.studies) + ' reviewed · ' + count(row.flagged) + ' flagged'
							: 'No studies in scope'}</dd>
					</div>
				{/each}
			</dl>
			<p class="mt-2 text-xs">Includes every comparable saved study, even repeats. A completed critique counts as a review. None qualifies as independent.</p>
		</details>
		{#if comparison.provenance}
			{@const provenance = comparison.provenance}
			<details class="min-w-0 rounded-md border border-sc-line p-3">
				<summary class="cursor-pointer font-medium text-sc-ink">Selected study · Plan and version history</summary>
				<dl class="mt-3 grid min-w-0 gap-x-4 gap-y-2 sm:grid-cols-[auto_minmax(0,1fr)]">
					<dt>Plan author</dt><dd>{label(provenance.author)} · {timestamp(provenance.declared_at)}</dd>
					<dt>Primary measure</dt><dd>{provenance.metric}</dd>
					<dt>Required sample</dt><dd>{provenance.sample}</dd>
					<dt>Test conditions</dt><dd>{provenance.conditions.join(' ')}</dd>
					<dt>Other explanation</dt><dd>{provenance.alternative}</dd>
					<dt>Open question</dt><dd>{provenance.question}</dd>
				</dl>
				<ol class="mt-3 grid min-w-0 divide-y divide-sc-line">
					{#each provenance.versions as version (version.id)}
						<li class="grid min-w-0 gap-1 py-2">
							<p class="font-medium text-sc-ink">Version {version.version} · Saved {timestamp(version.saved_at)}</p>
							<code class="break-all text-xs">{version.id}</code>
							{#if version.supersedes}
								<p>Supersedes version {version.version - 1}.{version.refines ? ' The review record was refined.' : ''}</p>
							{/if}
							{#if version.correction_reason}
								<p class="text-[#e7b24a]">Correction requested for this version · {label(version.correction_reason)}</p>
							{/if}
						</li>
					{/each}
				</ol>
				<p class="text-xs">Each version refers to the same measurements. A later review does not resolve earlier concerns automatically.</p>
			</details>
		{/if}
		{#if example}
			{#if comparison.related.length > 1}
				<label class="grid min-w-0 max-w-lg gap-1">
					Related study
					<select class="terminal-select min-w-0" bind:value={index}>
						{#each comparison.related as row, n}
							<option value={n}>{n + 1} · {relationship[row.relationship]} · {label(row.finding.conclusion)}</option>
						{/each}
					</select>
				</label>
			{/if}
			<div aria-live="polite" aria-atomic="true">
				<p class="font-medium text-sc-ink">
					{relationship[example.relationship]}{example.shared_input ? ' · Shared inputs' : ''}
				</p>
				<p>{example.reason}</p>
			</div>
		{/if}
	</div>
	<div class="grid min-w-0 items-start gap-3 {example ? 'lg:grid-cols-2' : ''}">
		<div class="terminal-card min-w-0">
			<h3 class="px-4 pt-3 font-semibold text-sc-ink">Selected study</h3>
			<ComparisonRecord item={comparison.anchor} view="detail" missionId={null} />
		</div>
		{#if example}
			{#key example.finding.id}
				<div class="terminal-card min-w-0">
					<h3 class="px-4 pt-3 font-semibold text-sc-ink">Related study · {index + 1} of {comparison.related.length} shown</h3>
					<ComparisonRecord item={example.finding} view="related" missionId={null} {through} />
				</div>
			{/key}
		{/if}
	</div>
</section>
