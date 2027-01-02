<script lang="ts">
	import { onMount } from 'svelte';
	import WalletAudit from './WalletAudit.svelte';
	import OrderQuality from './OrderQuality.svelte';
	import { getCoverage, portfolioError, type PerformanceAudit } from '$lib/api/portfolio';
	import { label, stamp, usd, width } from './display';

	let data: PerformanceAudit | null = null;
	let days = 30;
	let request = 0;
	let error = '';
	let busy = true;
	let evidence = '';
	let show = 15;
	let dimension = 'stage';
	async function run(window: number) {
		const token = ++request;
		days = window;
		busy = true;
		error = '';
		data = null;
		show = 15;
		try {
			const result = await getCoverage(days);
			if (request === token) data = result;
		} catch (err) {
			if (request === token) error = portfolioError(err);
		} finally {
			if (request === token) busy = false;
		}
	}
	onMount(() => { void run(days); return () => { request++; }; });
	$: trades = data?.trades.filter(t => !evidence || evidence === t.evidence) ?? [];
	$: byGroup = data?.groups.filter(t => t.dimension === dimension) ?? [];
</script>
<section class="grid min-w-0 gap-4 p-3 text-xs text-sc-ink2 md:p-4" data-testid="portfolio-performance" aria-label="Evidence coverage">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h3 class="text-[14px] font-semibold text-sc-ink">Closed trade coverage</h3>
			<p>All live books in this profile, including inactive strategies</p>
		</div>
		<div role="group" aria-label="Audit window" class="inline-flex gap-1">
			{#each [7, 30, 90, 365] as window}
				<button class="min-h-9 rounded px-3 hover:bg-sc-hover {window === days ? 'bg-sc-raise text-sc-ink' : ''}"
					aria-pressed={window === days} on:click={() => run(window)}>{window}d</button>
			{/each}
		</div>
	</div>
	{#if busy}
		<p role="status">Checking closed trades and cost receipts…</p>
	{:else if error}
		<p role="alert">{error} <button on:click={() => run(days)} class="min-h-9 text-sc-accent underline">Retry</button></p>
	{:else if data}
		<dl class="grid grid-cols-2 gap-4 border-y border-sc-line py-3 sm:grid-cols-4">
			{#each [['Desk P&L', data.desk_usd], ['Verified subset', data.verified_usd], ['Wallet after flows', null], ['Unexplained residual', null]] as [name, value]}
				<div><dt>{name}</dt><dd class="text-lg tabular-nums text-sc-ink">{usd(value)}</dd></div>
			{/each}
		</dl>
		<p role="status" class="leading-5">
			<b class="text-sc-ink">{data.verified} of {data.closes} closes verified · {data.closes - data.verified} excluded.</b>
			{data.positive_verified} of {data.positive} apparent winners have verified costs. Matching desk P&amp;L {usd(data.matched_desk_usd)}.
			Account cash history is incomplete. Wallet return and rankings remain unavailable.
		</p>
		<WalletAudit />
		<div>
			<div aria-hidden="true" class="flex h-2.5 w-full overflow-hidden rounded-sm bg-sc-line2">
				<i class="bg-sc-accent" style:width={width(data.verified, data.closes)}></i>
				<i class="bg-amber-400" style:width={width(data.modeled, data.closes)}></i>
			</div>
			<div class="mt-1 flex flex-wrap gap-1" role="group" aria-label="Select evidence">
				{#each ['', 'verified', 'modeled', 'unknown'] as key}
					<button class="min-h-9 rounded px-3 hover:bg-sc-hover {key === evidence ? 'bg-sc-raise text-sc-ink' : ''}"
						aria-pressed={key === evidence} on:click={() => { evidence = key; show = 15; }}>
						{key ? label(key) : 'All closes'} · {key === 'verified' ? data.verified : key === 'modeled' ? data.modeled : key === 'unknown' ? data.unknown : data.closes}
					</button>
				{/each}
			</div>
		</div>
		<div class="grid gap-4 lg:grid-cols-2">
			<div class="min-w-0">
				<h4 class="mb-2 font-semibold text-sc-ink">Coverage by
					<select bind:value={dimension} aria-label="Coverage breakdown" class="min-h-9 rounded border border-sc-line bg-sc-panel2 px-2">
						<option value="stage">Stage at entry</option><option value="family">Family</option><option value="asset">Asset</option>
					</select>
				</h4>
				<table class="w-full table-fixed text-right tabular-nums">
					<thead><tr><th class="text-left">{label(dimension)}</th><th>Verified / all</th><th>Desk P&amp;L</th><th>Verified P&amp;L</th></tr></thead>
					<tbody>
					{#each byGroup as group}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
							<th class="py-2 text-left font-medium text-sc-ink">{group.name}</th>
							<td>{group.verified} / {group.closes}</td><td>{usd(group.desk_usd)}</td><td>{usd(group.verified_usd)}</td>
						</tr>
					{/each}
					</tbody>
				</table>
				<p class="mt-2 leading-5">Verified notional {usd(data.verified_notional_usd)} of {usd(data.notional_usd)} · Original risk {usd(data.verified_risk_usd)} of {usd(data.risk_usd)} · {data.missing_risk} missing risk inputs</p>
				<div class="mt-3 border-t border-sc-line pt-3 leading-5">
					<h4 class="font-semibold text-sc-ink">Historical sizing</h4>
					{#if data.sizing.comparable}
						<p>Of {data.sizing.comparable} comparable entries, {data.sizing.increased} exceeded their allowance and {data.sizing.above_full} exceeded full size. {data.sizing.below_minimum} were below minimum at the recorded reference.</p>
					{:else}<p>No comparable entries in this window.</p>{/if}
					<p>{data.sizing.missing} entries lack the inputs for comparison.</p>
				</div>
			</div>
			<div class="min-w-0">
				<h4 class="mb-2 font-semibold text-sc-ink">{evidence ? label(evidence) : 'All closed trades'} · {trades.length}</h4>
				<div class="max-h-80 overflow-y-auto">
					{#each trades.slice(0, show) as trade (trade.trade_id)}
						<div class="grid grid-cols-[minmax(0,1fr)_auto] gap-2 border-t border-sc-line py-2">
							<div class="min-w-0 [overflow-wrap:anywhere]">
								<a class="text-sc-accent hover:underline" href={'/lab/strategy/' + encodeURIComponent(trade.strategy_id) + '#probation'}>{trade.strategy_id} · {trade.asset} · {trade.trade_id}</a>
								<p>{trade.network ?? 'Unknown network'} · Wallet {trade.wallet_alias ?? 'unverified'}</p>
								<p>{stamp(Date.parse(trade.closed_at))} · {label(trade.reason || trade.evidence)}</p>
							</div>
							<div class="text-right tabular-nums">Desk {usd(trade.desk_usd)}<br/>{label(trade.evidence)} {usd(trade.net_usd)}</div>
						</div>
					{:else}<p class="py-3">No closes in this selection.</p>{/each}
					{#if show < trades.length}<button on:click={() => show += 30} class="min-h-9 text-sc-accent">Show more</button>{/if}
				</div>
			</div>
		</div>
		{#if data.quality}<OrderQuality report={data.quality} />{/if}
		<p>Window {stamp(Date.parse(data.from))} – {stamp(Date.parse(data.to))} · Local display time</p>
	{/if}
</section>
