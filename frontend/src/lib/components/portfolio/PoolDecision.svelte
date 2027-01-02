<script lang="ts">
	import type { PoolDecision as Decision } from '$lib/api/pool';
	import { units, usd, width, price } from './display';
	import { pct, explanation, reasonText } from './poolDisplay';

	export let decision: Decision;
	$: fit = decision.fit;
	$: sizes = [...fit.trials, ...(fit.normal ? [fit.normal] : [])];
	$: focus = fit.selected ?? fit.normal;
	$: used = decision.after.checks;
</script>

<div class="grid min-w-0 gap-3 tabular-nums">
	{#if sizes.length}
		<div class="grid gap-2" aria-label="Tested order sizes">
			{#each sizes as size}
				<div class="grid min-w-0 grid-cols-[4rem_minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1">
					<span class="font-medium text-sc-ink">{size.tier==='1' ? 'Normal' : pct(size.tier)}</span>
					<div class="h-2.5 overflow-hidden rounded-sm bg-sc-line2" aria-hidden="true">
						<div class="h-full {size.blockers.length ? 'bg-amber-400/70' : fit.selected?.tier===size.tier ? 'bg-emerald-400' : 'bg-sc-accent'}" style:width={width(size.notional, fit.normal?.notional)}></div>
					</div>
					<span class="text-right text-sc-ink">{usd(size.notional)}</span>
					<span class="col-start-2 col-end-4 text-xs {size.blockers.length ? 'text-amber-300' : ''}">
						{units(size.units)} {decision.asset} · {explanation(size)}{fit.selected?.tier===size.tier ? ' · Selected' : ''}
					</span>
				</div>
			{/each}
		</div>
	{/if}
	{#if focus}
		<div class="grid grid-cols-2 gap-3 border-y border-sc-line py-3 sm:grid-cols-4">
			{#each [['Initial price risk',usd(focus.initial)], ['Loss at stop',usd(focus.forward)], ['Stressed loss',usd(focus.stress)], ['Smallest exit',usd(focus.exit_notional)]] as metric}
				<div><div class="text-xs">{metric[0]}</div><strong class="font-mono text-[14px] text-sc-ink">{metric[1]}</strong></div>
			{/each}
		</div>
		<p class="text-xs">Risk shown at {pct(focus.tier)} of normal size. Actual loss can exceed the stress estimate.</p>
	{/if}
	{#if decision.reasons.length}<p>{decision.reasons.map(reasonText).join(' · ')}</p>{/if}
	<details>
		<summary class="cursor-pointer text-sc-accent">Order bounds and portfolio limits</summary>
		{#if focus}
			<p class="mt-3">{decision.asset} · {decision.side} · {units(focus.requested)} requested · {units(focus.units)} after lot rounding</p>
			<p>Limit {price(focus.limit)} · Stop {price(focus.stop)} · Target {price(focus.target)}</p>
		{/if}
		<p class="my-2 text-xs">Queue rank {decision.rank} · {decision.competitors.length} ahead · {decision.status === 'blocked' ? 'Current usage before this order' : 'Usage after evaluation'}</p>
		{#each used as item}
			<div class="flex flex-wrap justify-between gap-1 border-b border-sc-line py-1">
				<span class="break-all">{reasonText(item.name)}</span>
				<span class:text-amber-300={Number(item.used)>Number(item.limit)}>{usd(item.used)} / {usd(item.limit)}</span>
			</div>
		{/each}
		{#each decision.after.coins as coin}
			<p class="mt-2">{coin.asset} · {coin.leverage}× cross · {units(coin.long_units)} long / {units(coin.short_units)} short · net {units(coin.signed_units)} · worst margin {usd(coin.margin)}</p>
			<p>Long emergency trigger {price(coin.long_trigger)} · Short emergency trigger {price(coin.short_trigger)}</p>
		{/each}
	</details>
</div>
