<script lang="ts">
	import { getPoolDrill, type Drill, type DrillStep } from '$lib/api/pool';
	import { units, usd, width } from './display';

	const title = { open_A:'Open long', open_B:'Open short', close_A:'Close long', close_B:'Close short' };
	let report: Drill | null = null;
	let busy = false;
	let error = false;
	let selected = 1;
	$: step = report?.steps[selected];

	function valid(d: DrillStep) {
		return d.matched && d.event in title && !!d.receipt &&
			[d.price,d.long,d.short,d.net,d.size,d.notional,d.net_pnl,d.equity,d.margin,d.stress].every(
				value => typeof value === 'string' && value !== '' && Number.isFinite(Number(value))
			) && (d.net === '0' ? d.stop === null : Number(d.stop) > 0);
	}
	async function play(longFirst: boolean) {
		if (busy) return;
		busy = true;
		error = false;
		report = null;
		try {
			const result = await getPoolDrill(longFirst);
			if (result?.version !== 1 || result.network !== 'simulation' || !result.synthetic ||
				result.activation_allowed !== false || result.exit_first !== (longFirst ? 'A' : 'B') ||
				!result.clean || !result.disarmed || result.steps?.length !== 4 ||
				!result.steps.every(valid)) throw new Error('incomplete');
			report = result;
			selected = 1;
		} catch {
			error = true;
		} finally {
			busy = false;
		}
	}
</script>

<section class="grid min-w-0 gap-3 border-t border-sc-line pt-4" aria-label="BTC netting walkthrough" data-testid="pool-drill">
	<div class="flex flex-wrap items-center justify-between gap-3">
		<div>
			<h3 class="text-base font-semibold text-sc-ink">Two strategies, one BTC position</h3>
			<p>Four simulated fills on a fictional $10,000 account. Choose which strategy exits first.</p>
		</div>
		<div class="flex flex-wrap gap-2">
			{#each [false,true] as longFirst}
				<button type="button" class="terminal-button min-h-10" disabled={busy}
					aria-pressed={report?.exit_first===(longFirst?'A':'B')} on:click={() => play(longFirst)}>
					{longFirst?'Long exits first':'Short exits first'}
				</button>
			{/each}
		</div>
	</div>
	{#if busy}<p role="status">Reconciling simulated orders and stops…</p>{/if}
	{#if error}<p role="alert" class="text-amber-300">The simulation could not be verified. Choose an exit order to retry.</p>{/if}
	{#if report && step}
		<div class="grid min-w-0 grid-cols-2 gap-2 lg:grid-cols-4" role="group" aria-label="Select a fill">
			{#each report.steps as item,index}
				<button type="button" class="min-w-0 rounded-md border border-sc-line p-2.5 text-left tabular-nums hover:border-sc-accent focus-visible:outline focus-visible:outline-sc-accent"
					class:border-sc-accent={selected===index} class:bg-sc-line2={selected===index}
					aria-pressed={selected===index} on:click={() => selected=index}>
					<span class="font-semibold text-sc-ink">{index + 1} · {title[item.event]}</span>
					<span class="mt-1 block">{usd(item.price)}</span>
					<span class="block text-xs">Net {units(item.net)} BTC</span>
				</button>
			{/each}
		</div>
		<div class="grid min-w-0 gap-4 rounded-md border border-sc-line p-3 lg:grid-cols-2" aria-live="polite">
			<div class="grid min-w-0 content-start gap-2">
				<div class="flex flex-wrap justify-between gap-2 font-medium text-sc-ink">
					<span>A · Long {units(step.long)}</span><span>B · Short {units(step.short)}</span>
				</div>
				<div class="grid grid-cols-2 gap-0.5" aria-hidden="true">
					<div class="flex justify-end rounded-l bg-sc-line2">
						<div class="h-2 rounded-l bg-emerald-400" style:width={width(step.long,step.size)}></div>
					</div>
					<div class="rounded-r bg-sc-line2">
						<div class="h-2 rounded-r bg-orange-400" style:width={width(step.short,step.size)}></div>
					</div>
				</div>
				<p class="text-base font-semibold text-sc-ink">Venue balance · {units(step.net)} BTC · {usd(step.notional)}</p>
				{#if selected===1}
					<p>Net flat. Both strategies still have exits to manage. Margin stays reserved for either side to reopen.</p>
				{:else if selected===2}
					<p>New entries are paused. This authorized exit restores the remaining {step.net.startsWith('-')?'short':'long'} at its original BTC quantity. Its dollar value moved with the price.</p>
				{:else if selected===3}
					<p>Both exits settled. The simulated account is disarmed and has no outstanding orders.</p>
				{:else}
					<p>The approved 50% trial on a $200 fixed order opens {units(step.size)} BTC. An independent check confirms stop coverage.</p>
				{/if}
			</div>
			<div class="min-w-0">
				<dl class="grid min-w-0 grid-cols-2 gap-x-2 gap-y-2 tabular-nums">
					<div><dt>Exit margin reserved</dt><dd class="text-sc-ink">{usd(step.margin)}</dd></div>
					<div><dt>Stress estimate</dt><dd class="text-sc-ink">{usd(step.stress)}</dd></div>
					<div><dt>Emergency stop</dt><dd class="text-sc-ink">{step.stop ? usd(step.stop):'No net position'}</dd></div>
					<div><dt>Legs watched</dt><dd class="text-sc-ink">{step.watched}</dd></div>
					<div><dt>Gross P&amp;L</dt><dd class="text-sc-ink">{usd(step.gross)}</dd></div>
					<div><dt>After costs</dt><dd class="text-sc-ink">{usd(step.net_pnl)}</dd></div>
				</dl>
				<details class="mt-3 text-xs">
					<summary class="cursor-pointer text-sc-accent">Fill receipt</summary>
					<p>{step.side} {units(step.size)} BTC · {step.reduce_only?'Reduce only':'Exposure permitted'} · Fee {usd(step.fee)}</p>
					<p>Funding to date {usd(step.funding)} · Equity {usd(step.equity)}</p>
					<p class="break-all">Receipt {step.receipt}</p>
				</details>
			</div>
		</div>
		<p class="text-xs">{report.settled_cycles} settled cycles · Total fees {usd(report.fees)} · Final P&amp;L {usd(report.net_pnl)}. Identical fills are assumed in both cases. Actual costs, fills and available margin can differ.</p>
	{/if}
</section>
