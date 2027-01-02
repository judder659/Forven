<script lang="ts">
	import { usd, price } from '$lib/components/portfolio/display';
	import { amount, percent, riskLink, type Scope, type Position } from './overview';

	export let scope: Scope;
	export let positions: Position[] | null;
	export let asset: string;
	export let count: number | undefined;
	$: assets = [...new Set(positions?.map(p => p.asset).filter(Boolean))].sort();
	$: filtered = positions?.filter(p => !asset || p.asset === asset);
	$: displayCount = count ?? positions?.length;
</script>

<section class="min-w-0 rounded-xl border border-sc-line bg-sc-panel p-[var(--space)]" aria-label="Open positions">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h2 class="text-[15px] font-semibold tracking-tight text-sc-ink">
				Open {scope === 'paper' ? 'paper' : 'live'} positions{displayCount != null ? ` (${displayCount})` : ''}
			</h2>
			<p class="mt-0.5 text-xs text-sc-ink3">
				{scope === 'paper'
					? 'Each strategy trades its own $10,000 simulated sandbox.'
					: 'Position size is what you hold; Risk at stop is what you could lose if the stop triggers.'}
			</p>
		</div>
		<a class="text-xs font-medium text-sc-accent hover:underline" href={scope === 'paper' ? '/paper-trades' : '/live-trades'}>Open trading desk →</a>
	</div>

	{#if assets.length || asset}
		<div class="mt-3 flex flex-wrap gap-1.5">
			{#each ['', ...assets] as item}
				<a class="rounded-full border px-3 py-1 text-xs font-medium transition-colors {asset === item ? 'border-sc-accent bg-sc-accent/15 text-sc-accent' : 'border-sc-line2 text-sc-ink2 hover:border-sc-ink4 hover:text-sc-ink'}"
					aria-current={asset === item ? 'page' : undefined} href={riskLink(scope, 'exposure', item)}>{item || 'All'}</a>
			{/each}
		</div>
	{/if}

	{#if filtered?.length}
		<div class="mt-3 max-h-[28rem] overflow-auto">
			<table class="w-full border-collapse text-[12.5px]">
				<thead>
					<tr class="border-b border-sc-line text-left font-plex-cond text-[11px] font-semibold uppercase tracking-[0.06em] text-sc-ink3">
						<th class="py-2 pr-3">Coin</th>
						<th class="py-2 pr-3">Strategy</th>
						{#if scope === 'live'}
							<th class="py-2 px-3 text-right">Size</th>
							<th class="py-2 px-3 text-right">Stop Price</th>
						{/if}
						<th class="py-2 px-3 text-right">{scope === 'paper' ? 'Sandbox Risk' : 'Risk at Stop'}</th>
						{#if scope === 'live'}
							<th class="py-2 pl-3 text-right">Protection</th>
						{/if}
					</tr>
				</thead>
				<tbody class="divide-y divide-sc-line">
					{#each filtered as row}
						{@const isShort = (row.side ?? '').toLowerCase() === 'short' || (row.side ?? '').toLowerCase() === 'sell'}
						<tr class="transition-colors hover:bg-sc-hover">
							<td class="whitespace-nowrap py-2.5 pr-3">
								<span class="font-semibold text-sc-ink">{row.asset || 'Unknown'}</span>
								{#if row.side}
									<span class="ml-1.5 inline-block rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide {isShort ? 'bg-red-500/15 text-red-300' : 'bg-emerald-500/15 text-emerald-300'}">
										{row.side}
									</span>
								{/if}
							</td>
							<td class="py-2.5 pr-3 text-sc-ink2">
								{#if row.strategy}
									<a class="font-mono text-xs text-sc-accent hover:underline" href={'/lab/strategy/' + encodeURIComponent(row.strategy)}>{row.strategy}</a>
								{:else}
									<span class="text-sc-ink3">Unassigned</span>
								{/if}
								{#if scope === 'live' && row.book}
									<span class="ml-2 text-[11px] text-sc-ink3">· {row.book}</span>
								{/if}
							</td>
							{#if scope === 'live'}
								<td class="whitespace-nowrap py-2.5 px-3 text-right font-mono text-xs text-sc-ink2">{usd(row.size)}</td>
								<td class="whitespace-nowrap py-2.5 px-3 text-right font-mono text-xs {row.stop ? 'text-sc-ink2' : 'text-amber-300'}">
									{row.stop ? price(row.stop) : 'None'}
								</td>
							{/if}
							<td class="whitespace-nowrap py-2.5 px-3 text-right font-mono text-xs font-semibold text-sc-ink">
								{#if scope === 'paper'}
									{amount(row.risk) ? percent(row.risk) : 'Unknown'}
								{:else}
									{usd(row.risk)}
								{/if}
							</td>
							{#if scope === 'live'}
								<td class="whitespace-nowrap py-2.5 pl-3 text-right">
									{#if row.stop}
										<span class="inline-flex items-center rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2 py-0.5 text-[11px] font-medium text-emerald-300">Stop set</span>
									{:else}
										<span class="inline-flex items-center rounded-full border border-amber-500/35 bg-amber-500/10 px-2 py-0.5 text-[11px] font-medium text-amber-300">Needs stop</span>
									{/if}
								</td>
							{/if}
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{:else}
		<p class="mt-4 text-xs text-sc-ink2">
			{asset ? 'No open positions for ' + asset + '.' : count === 0 ? 'No open positions right now.' : 'Position details unavailable. Check the trading desk.'}
		</p>
	{/if}
</section>
