<script lang="ts">
	import type { MissionExperiment } from '$lib/api/researchMissions';
	import { evidenceLabel } from './reviewDecisions';

	export let experiment: MissionExperiment;
	export let ids: string[];

	function showEvidence(id: string) {
		const target = document.getElementById('evidence-' + experiment.id + '-' + id);
		const details = target?.closest('details');
		if (details) details.open = true;
		target?.focus();
	}
</script>

{#if ids.length}
	<ul class="flex min-w-0 flex-wrap gap-x-3 gap-y-1 text-xs">
		{#each ids as id}
			<li class="min-w-0">
				{#if experiment.evidence.some(item => item.id === id)}
					<button type="button" title={id} class="py-1 text-left text-sc-accent underline" on:click={() => showEvidence(id)}>
						{evidenceLabel(experiment, id)}
					</button>
				{:else}
					<span class="text-[#e7b24a]">Unavailable reference · {id}</span>
				{/if}
			</li>
		{/each}
	</ul>
{/if}
