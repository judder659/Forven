<script lang="ts">
	import type { Dimension, PortfolioSnapshot } from '$lib/api/portfolio';
	import OrderHistory from './OrderHistory.svelte';
	import { label, nextStep, price, receiptLink, stamp, usd, viewLink, width } from './display';

	export let data: PortfolioSnapshot;
	export let stale = false;

	const dimensions: [Dimension, string][] = [
		['asset', 'Asset'], ['cluster', 'Cluster'], ['side', 'Direction'], ['family', 'Family'], ['stage', 'Stage']
	];
	let group: Dimension = 'asset';
	let selected = '';
	$: rows = data.groups.filter(r => r.dimension === group).sort((a, b) => Number(b.risk_usd) - Number(a.risk_usd));
	$: largest = Math.max(0, ...rows.map(r => Number(r.risk_usd)));
	$: selection = rows.some(r => r.name === selected) ? selected : '';
	$: legs = data.legs.filter(r => !selection || r[group] === selection);
	$: assets = data.assets.filter(a => !selection || legs.some(r => r.asset === a.asset));
	$: floors = data.floors;
	$: safe = !stale && data.available;
	$: metrics = [
		['From mark to stops', usd(data.budget.forward_usd)], ['Gross at entry', usd(data.budget.gross_usd)],
		['Initial margin', usd(data.budget.margin_usd)], ['Daily room', usd(safe ? floors.daily_room_usd : null)],
		['Drawdown room', usd(safe ? floors.drawdown_room_usd : null)]
	];
</script>

<div class="grid min-w-0 gap-4 p-3 md:p-4" data-testid="portfolio-exposure">
	<dl class="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
		{#each metrics as [name, value]}
			<div><dt class="text-xs text-sc-ink2">{name}</dt><dd class="mt-1 text-base font-medium tabular-nums text-sc-ink">{value}</dd></div>
		{/each}
	</dl>
	{#if data.wallets?.length}
		<section class="grid min-w-0 gap-2 text-xs text-sc-ink2" aria-label="Wallet margin">
			<h4 class="font-semibold text-sc-ink">Margin by wallet</h4>
			{#each data.wallets as wallet}
				<div class="grid min-w-0 items-center gap-2 border-t border-sc-line pt-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
					<div class="min-w-0 [overflow-wrap:anywhere]">
						<b class="text-sc-ink">{label(wallet.book)}</b> · {usd(wallet.equity_usd)} equity
						<div class="mt-1 h-1.5 overflow-hidden rounded bg-sc-line2" aria-hidden="true">
							<div class="h-full bg-sc-accent" style:width={width(wallet.charged_usd, wallet.limit_usd)}></div>
						</div>
					</div>
					<dl class="grid grid-cols-2 gap-2 tabular-nums sm:grid-cols-4">
						{#each [['Venue', usd(wallet.reported_margin_usd)], ['Local', usd(wallet.local_margin_usd)],
							['Margin cap', usd(wallet.limit_usd)], ['Room', wallet.book === 'master' ? 'Reserve' : usd(safe ? wallet.remaining_usd : null)]] as [name,value]}
							<div><dt>{name}</dt><dd class="text-sc-ink">{value}</dd></div>
						{/each}
					</dl>
				</div>
			{/each}
			<p class="leading-5">Each wallet uses the larger of venue margin and local commitments. Room applies to margin only. An order still needs all other checks.</p>
		</section>
	{/if}
	<details class="text-xs leading-5 text-sc-ink2">
		<summary class="cursor-pointer text-sc-accent">How the limits and data ages are measured</summary>
		<p class="mt-2">Open and pending risk use loss from entry to stop. Daily and drawdown room use current equity less the relevant floor and remaining loss from the mark. Slippage, fees, funding and gaps can increase losses. These figures cover all local live books.</p>
		<p>Equity {usd(data.equity_usd)} · Day start {usd(floors.start_usd)} · Daily floor {usd(floors.daily_floor_usd)} · High water {usd(floors.peak_usd)} · Drawdown floor {usd(floors.drawdown_floor_usd)}</p>
		<p>Equity {stamp(data.equity_ms)} · Prices {stamp(data.mark_ms)} · Position display {stamp(data.synced_ms)} · Netting {stamp(data.sweep_ms)} · Watcher {stamp(data.watcher_ms)}</p>
		{#if data.scope.network === 'mainnet'}
			<p>Verified reconciliation {stamp(data.reconciled_ms)} · Requires a successful account check for this wallet. Position display updates alone cannot clear a hold.</p>
		{/if}
	</details>
	{#if data.orders?.length}
		<OrderHistory orders={data.orders} {stale} />
	{/if}
	<div class="flex flex-wrap items-center justify-between gap-2 border-t border-sc-line pt-3">
		<h3 class="font-semibold text-sc-ink">Risk at stops</h3>
		<div class="flex flex-wrap gap-1" role="group" aria-label="Group exposure by">
			{#each dimensions as [key, name]}
				<button class="min-h-9 rounded px-3 text-xs {group === key ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink2 hover:bg-sc-hover'}"
					aria-pressed={group === key} on:click={() => { group = key; selected = ''; }}>{name}</button>
			{/each}
		</div>
	</div>
	{#if rows.length}
		<div class="grid min-w-0 gap-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
			<div class="min-w-0">
				<p class="mb-2 text-xs text-sc-ink2">Select a row to inspect its positions. Bars scale to the largest group.</p>
				<table class="w-full table-fixed text-right text-xs tabular-nums">
					<thead class="text-sc-ink2"><tr>
						<th class="w-[29%] text-left">{label(group)}</th><th class="hidden md:table-cell" aria-label="Relative risk"></th>
						<th class="py-1 md:w-[17%]"><i class="mr-1 inline-block h-2 w-2 bg-sc-accent"></i>Long</th>
						<th class="md:w-[17%]"><i class="mr-1 inline-block h-2 w-2 bg-amber-400"></i>Short</th>
						<th class="md:w-[18%]">Total</th>
					</tr></thead>
					<tbody>
					{#each rows as row (row.name)}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere] {selection === row.name ? 'bg-sc-raise' : ''}">
							<th scope="row" class="text-left font-medium">
								<button aria-pressed={selection === row.name} class="min-h-10 w-full text-left text-sc-accent hover:underline"
									on:click={() => selected = selection === row.name ? '' : row.name}>{row.name}</button>
							</th>
							<td class="hidden px-1 md:table-cell"><div aria-hidden="true" class="flex h-2 overflow-hidden rounded-sm bg-sc-line">
								<i class="bg-sc-accent" style:width={width(row.long_usd, largest)}></i>
								<i class="bg-amber-400" style:width={width(row.short_usd, largest)}></i>
							</div></td>
							<td>{usd(row.long_usd)}</td><td>{usd(row.short_usd)}</td><td class="font-medium text-sc-ink">{usd(row.risk_usd)}</td>
						</tr>
					{/each}
					</tbody>
				</table>
			</div>
			<div class="min-w-0">
				<div class="mb-1 flex flex-wrap items-center justify-between gap-2">
					<h4 class="font-medium text-sc-ink">{selection || 'All positions'} · {legs.length}</h4>
					{#if selection}
						<button class="min-h-8 text-xs text-sc-accent underline" on:click={() => selected = ''}>Show all</button>
					{/if}
				</div>
				<div class="max-h-72 overflow-y-auto">
					{#each legs as leg (leg.trade_id)}
						<div class="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-1 border-t border-sc-line py-2 text-xs">
							<div class="min-w-0 [overflow-wrap:anywhere]">
								<a class="text-sc-accent hover:underline" href={viewLink('decisions', { strategy_id: leg.strategy_id })}>{leg.strategy_id}</a>
								<span class="ml-1 text-sc-ink">{leg.side} {leg.units} {leg.asset}</span> · {leg.book} · {label(leg.stage)}
								<p class="mt-1">Entry {price(leg.entry)} · Mark {price(leg.mark)} · Stop {price(leg.stop)}</p>
								{#if leg.pending && leg.claimed_ms}
									<p class="mt-1">Submitted {leg.submitted_units ?? 'Unknown'} · Reported {leg.reported_units ?? 'Unknown'} · Limit {price(leg.limit_price)}</p>
								{/if}
								{#if leg.issue}
									<p class="mt-1 text-sc-ink"><strong>{label(leg.issue)}</strong> · {nextStep(leg.issue)}</p>
								{/if}
							</div>
							<div class="text-right">
								<b class="block tabular-nums text-sc-ink">{leg.pending ? 'Pending ' : ''}{usd(leg.risk_usd)}</b>
								{#if leg.decision_id}
									<a class="inline-flex min-h-8 items-center text-sc-accent hover:underline" href={receiptLink(leg.decision_id)}>Receipt →</a>
								{:else}<span>{leg.source ? label(leg.source) : 'Legacy'} {leg.trade_id}</span>{/if}
							</div>
						</div>
					{/each}
				</div>
			</div>
		</div>
	{:else}
		<p class="py-3 text-sm">{safe ? 'Reconciled book. No open or pending positions.' : 'Exposure unknown. Verify the account, positions and protection.'}</p>
	{/if}
	{#if assets.length}
		<div class="border-t border-sc-line pt-3">
			<h4 class="font-semibold text-sc-ink">Net venue positions</h4>
			<p class="mt-1 text-xs leading-5">Main wallet units plus carry should match the exchange. The total across wallets includes separate books. Pending orders are excluded.</p>
			<table class="mt-2 w-full table-fixed text-right text-xs tabular-nums">
				<thead class="text-sc-ink2"><tr><th class="text-left">Asset</th><th>All wallets</th><th>Main wallet</th><th>Carry</th><th>Exchange</th><th>Disaster stop</th></tr></thead>
				<tbody>
					{#each assets as asset (asset.asset)}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
							<th scope="row" class="py-2 text-left">{asset.asset}</th><td>{asset.signed_units}</td><td>{asset.main_units ?? 'Unknown'}</td>
							<td>{asset.carry_units} {asset.carry_pending_ms ? '· Pending' : ''}</td><td>{asset.venue_units ?? 'Unknown'}</td>
							<td>{usd(asset.disaster_stop)}</td>
						</tr>
						{#if asset.issue}
							<tr><td colspan="6" class="pb-2 text-left text-sc-ink">{asset.asset} · {label(asset.issue)}. {nextStep(asset.issue)}</td></tr>
						{/if}
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</div>
