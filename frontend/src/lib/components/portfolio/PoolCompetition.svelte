<script lang="ts">
	import type { Preview } from '$lib/api/pool';
	import { usd, width } from './display';
	import { pct, reasonText } from './poolDisplay';
	export let preview: Preview;
	let oneCoin = false;
	const choices: [boolean,string][] = [[false,'60 markets'],[true,'BTC only']];
	$: results = preview.competition.filter(item => (item.markets === 1) === oneCoin);
</script>

<section data-testid="pool-competition" aria-label="Simultaneous signals" class="grid min-w-0 gap-3 rounded-md border border-sc-line2 bg-sc-panel2 p-3 tabular-nums">
	<div class="flex flex-wrap items-baseline justify-between gap-1">
		<h3 class="text-base font-semibold text-sc-ink">If 60 signals arrive together</h3>
		<span class="text-xs text-sc-accent">Simulation only</span>
	</div>
	<p>Start flat with {usd(preview.scenario.equity)}. Each strategy requests the same {preview.scenario.side} order. Waiting strategies reserve $0.</p>
	<div role="group" aria-label="Market concentration" class="grid grid-cols-2 gap-1 rounded border border-sc-line p-1">
		{#each choices as [single, label]}
			<button type="button" class="min-h-9 rounded px-1 text-sm {oneCoin === single ? 'bg-sc-raise font-semibold text-sc-ink' : 'text-sc-accent'}"
				on:click={() => oneCoin = single} aria-pressed={oneCoin === single}>{label}</button>
		{/each}
	</div>
	{#each results as row}
		<div class="grid min-w-0 gap-1.5 border-b border-sc-line pb-3">
			<div class="flex flex-wrap items-baseline justify-between gap-1 text-sc-ink">
				<h4 class="font-medium">{row.stage === 'trial' ? 'Reduced trials' : 'Already graduated'}</h4>
				<strong class="font-mono text-base">{row.admitted} / {row.signals} fit</strong>
			</div>
			{#if row.tier && row.notional}
				<p>{pct(row.tier)} size · {usd(row.notional)} each</p>
			{/if}
			<div class="flex flex-wrap justify-between gap-1 text-xs">
				<span>Stressed loss</span><span>{usd(row.spent)} of {usd(row.cap)}</span>
			</div>
			<div aria-hidden="true" class="h-2 rounded bg-sc-line2"><div class="h-full rounded {row.stage === 'trial' ? 'bg-teal-400' : 'bg-sc-accent'}" style:width={width(row.spent,row.cap)}></div></div>
			{#if row.first_hold}
				<p class="text-xs">{row.admitted ? 'Next order blocked' : 'Orders blocked'} · {reasonText(row.first_hold)}</p>
			{/if}
		</div>
	{/each}
	<p class="text-xs">Each row is a separate scenario with adverse stop fills included. Actual capacity changes with prices, existing positions and risk limits.</p>
</section>
