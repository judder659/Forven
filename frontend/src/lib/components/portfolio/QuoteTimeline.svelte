<script lang="ts">
	import type { QuoteEvidence } from '$lib/api/portfolio';
	import { price, utcStamp, units, usd } from './display';

	export let data: QuoteEvidence;
	export let observed: boolean;
	export let exit = false;

	const titles = { signal: 'Signal known', decision: 'Decision', arrival: 'Order arrival' };
	$: costs = [
		['Price move during delay', data.costs.delay_usd], ['Fill vs arrival', data.costs.fill_usd],
		['Fees after rebates', data.costs.fees_usd], ['Unfilled quantity cost', data.costs.unfilled_usd]
	];
</script>

<details class="border-t border-sc-line pt-2" data-testid="quote-evidence">
	<summary class="min-h-8 cursor-pointer text-sc-accent">{exit ? 'Exit' : observed ? 'Observed' : 'Simulated'} quotes and execution costs</summary>
	<div class="grid gap-1 tabular-nums">
		{#each data.stages as step}
			<div class="border-l-2 pl-2.5 py-1 {step.quote ? 'border-sc-accent' : 'border-sc-line2'}">
				<div class="flex flex-wrap justify-between gap-x-2">
					<b class="text-sc-ink">{exit && step.stage === 'decision' ? 'Exit requested' : titles[step.stage]}</b><span>{utcStamp(step.at_ms)}</span>
				</div>
				{#if step.quote}
					<p class="my-1">Mid {price(step.quote.mid)} · {step.quote.age_ms} ms old</p>
					<dl class="grid grid-cols-2 gap-2">
						<div><dt>Best bid</dt><dd class="text-sc-ink">{price(step.quote.bid)}</dd><dd>{units(step.quote.bid_units)} units</dd></div>
						<div><dt>Best ask</dt><dd class="text-sc-ink">{price(step.quote.ask)}</dd><dd>{units(step.quote.ask_units)} units</dd></div>
					</dl>
					<p class="mt-1 text-[11px]">Venue {utcStamp(step.quote.at_ms)} · Received {utcStamp(step.quote.received_ms)}</p>
				{:else}
					<p>No verified quote at this stage.</p>
				{/if}
			</div>
		{/each}
		<dl class="mt-1 border-t border-sc-line py-1 leading-5">
			{#each costs as [name, value]}
				<div class="flex flex-wrap justify-between gap-x-2"><dt>{name}</dt><dd>{usd(value)}</dd></div>
			{/each}
			<div class="flex flex-wrap justify-between gap-x-2 font-semibold text-sc-ink">
				<dt>Implementation shortfall</dt><dd>{usd(data.costs.shortfall_usd)}</dd>
			</div>
		</dl>
		<p class="leading-5">Positive amounts are costs. Negative amounts are improvements.{#if observed} Total cost needs reconciled fills and fees.{/if}</p>
		{#if data.costs.markout_usd != null}
			<p class="leading-5">Post-fill markout {usd(data.costs.markout_usd)} · Positive is favorable. Excluded from total cost.</p>
		{/if}
	</div>
</details>
