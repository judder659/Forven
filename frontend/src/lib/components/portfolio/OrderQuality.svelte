<script lang="ts">
	import type { DecimalValue, ExecutionQuality } from '$lib/api/portfolio';
	import { label, usd, width } from './display';

	export let report: ExecutionQuality;
	let phase: 'entry' | 'exit' = 'entry';
	let group = '';
	const phases = ['entry', 'exit'] as const;
	const bps = (value: DecimalValue) => value == null ? 'Unknown' : Number(value).toFixed(2) + ' bps';
	function duration(value: DecimalValue) {
		if (value == null) return 'Unknown';
		const v = Number(value);
		if (v >= 60000) return (v / 60000).toFixed(1) + ' min';
		if (v >= 1000) return (v / 1000).toFixed(2) + ' s';
		return Number(v.toFixed(3)) + ' ms';
	}
	$: groups = report.groups.filter(g => g.phase === phase);
	$: sample = groups.find((_, i) => String(i) === group) ?? report[phase];
	$: entry = phase === 'entry';
</script>

<section class="grid min-w-0 gap-3 border-y border-sc-line bg-sc-panel2 p-3 leading-5" aria-label="Execution quality" data-testid="order-quality">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h4 class="font-semibold text-sc-ink">Execution quality</h4>
			<p>Mainnet · {entry ? 'Entry submission records' : 'Exit reports'} in the selected window</p>
		</div>
		<div role="group" aria-label="Order phase" class="flex gap-1">
			{#each phases as p}
				<button class="min-h-9 rounded px-3 hover:bg-sc-hover {phase === p ? 'bg-sc-raise text-sc-ink' : ''}"
					aria-pressed={phase === p} on:click={() => { phase = p; group = ''; }}>
					{p === 'entry' ? 'Entries' : 'Exits'} · {report[p].reports}
				</button>
			{/each}
		</div>
	</div>
	{#if !report[phase].reports}
		<p>No {phase} records in this window. Timing and price costs are unknown.</p>
	{:else}
		<div class="flex min-w-0 flex-wrap items-center justify-between gap-2">
			<select class="min-h-9 min-w-0 max-w-full rounded border border-sc-line2 bg-sc-panel px-2 text-sc-ink"
				aria-label="Execution sample" bind:value={group}>
				<option value="">All assets and wallets</option>
				{#each groups as g, i}
					<option value={String(i)}>{g.asset} · {label(g.side)} · {label(g.source)} · {g.wallet} ({g.reports})</option>
				{/each}
			</select>
			<p class="tabular-nums">{sample.fills} fills · {sample.partials} partial · {sample.declined} {entry ? 'refused' : 'unfilled'} · {sample.unknown} unknown</p>
		</div>
		<div aria-live="polite">
			<div class="flex flex-wrap justify-between gap-x-2">
				<b class="text-sc-ink">{sample.arrival_samples} of {sample.fills} fills have valid arrival quotes</b>
				{#if sample.fills}<span>{usd(sample.covered_usd)} of {usd(sample.filled_usd)} filled value</span>{/if}
			</div>
			{#if sample.fills}
				<div aria-hidden="true" class="mt-2 h-1.5 overflow-hidden rounded bg-sc-line2">
					<div class="h-full bg-sc-accent" style:width={width(sample.covered_usd, sample.filled_usd)}></div>
				</div>
			{/if}
			<dl class="mt-3 grid grid-cols-2 gap-3 tabular-nums lg:grid-cols-4">
				<div>
					<dt>Fill vs arrival</dt><dd class="text-sm font-semibold text-sc-ink">{usd(sample.fill_usd)}</dd>
					<dd>{bps(sample.fill_bps)} · {sample.arrival_samples} priced</dd>
				</div>
				<div>
					<dt>Decision to arrival</dt><dd class="text-sm font-semibold text-sc-ink">{usd(sample.delay_usd)}</dd>
					<dd>{bps(sample.delay_bps)} · {sample.paired_samples} paired</dd>
				</div>
				<div>
					<dt>Response time · p95</dt><dd class="text-sm font-semibold text-sc-ink">{duration(sample.p95_response_ms)}</dd>
					<dd>Median {duration(sample.median_response_ms)} · {sample.response_samples} timed</dd>
				</div>
				{#if entry}
					<div>
						<dt>Stop verification · p95</dt><dd class="text-sm font-semibold text-sc-ink">{duration(sample.p95_protection_ms)}</dd>
						<dd>{sample.protection_samples} of {sample.fills} verified</dd>
					</div>
				{/if}
			</dl>
		</div>
		<details>
			<summary class="min-h-7 cursor-pointer text-sc-accent">What these measurements cover</summary>
			<p>Positive costs mean the price moved against the order. Negative costs mean the price moved in its favor. Each rate uses the filled quantity and the relevant starting mid price. The two samples can differ. Fees and missed trades are excluded.</p>
			<p class="mt-1">Response time covers local submission to acknowledgement for reported fills. The 95th percentile, or p95, shows the slower end of the sample. {entry ? 'Stop verification measures time from acknowledgement to the first independent observation. This can include polling delay.' : 'Only recorded exits are visible. Carry and estimated closes remain unknown.'}</p>
		</details>
	{/if}
</section>
