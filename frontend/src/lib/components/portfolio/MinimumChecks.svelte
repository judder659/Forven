<script lang="ts">
	import { lotChecks, type DecisionPage } from '$lib/api/portfolio';
	import { label, viewLink, width } from './display';

	export let summary: DecisionPage;
	export let params: Record<string, string>;

	$: amounts = summary.lot_checks ?? {};
	$: measured = summary.total - (amounts.unchecked ?? 0);
	$: shortfall = measured - (amounts.fits ?? 0);
	$: groups = lotChecks.filter(key => amounts[key]);
</script>

<section class="space-y-2 border-b border-sc-line py-3" aria-label="Order minimum checks">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h4 class="text-[13px] font-semibold text-sc-ink">Order minimum</h4>
		{#if params.lot_check}
			<a href={viewLink('decisions', {...params, lot_check: undefined})}
				class="inline-flex min-h-9 items-center text-sc-accent hover:underline">Clear size filter · {label(params.lot_check)}</a>
		{/if}
	</div>
	{#if measured}
		<p><b class="text-sc-ink">{shortfall} of {measured}</b> measured {measured === 1 ? 'request' : 'requests'} fell below the minimum after rounding.</p>
	{:else}
		<p>No measured order sizes in this selection.</p>
	{/if}
	{#if groups.length}
		<div aria-hidden="true" class="flex h-2 overflow-hidden rounded-sm bg-sc-line2">
			{#each groups as key}
				<div class={key === 'fits' ? 'bg-sc-accent' : key === 'unchecked' ? 'bg-sc-ink2' : 'bg-amber-400'}
					style:width={width(amounts[key], summary.total)}></div>
			{/each}
		</div>
		<div class="flex flex-wrap gap-x-4 gap-y-1">
			{#each groups as key}
				<a href={viewLink('decisions', {...params, lot_check: key})} aria-current={params.lot_check === key ? 'true' : undefined}
					class="inline-flex min-h-9 items-center gap-1.5 text-sc-ink hover:underline">
					<i aria-hidden="true" class="h-2 w-2 rounded-full {key === 'fits' ? 'bg-sc-accent' : key === 'unchecked' ? 'bg-sc-ink2' : 'bg-amber-400'}"></i>
					{label(key)} · {amounts[key]}
				</a>
			{/each}
		</div>
	{/if}
	<p class="leading-5">
		Counts include repeated signal checks. Meeting the minimum still requires every entry check.
		{#if summary.incomplete_observations}<span class="text-amber-300">{summary.incomplete_observations} {summary.incomplete_observations === 1 ? 'observation came from an incomplete scan' : 'observations came from incomplete scans'}.</span>{/if}
	</p>
</section>
