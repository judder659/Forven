<script lang="ts">
	import TradeTiming from './TradeTiming.svelte';
	import type { StrictOrder } from '$lib/api/portfolio';
	import { label, nextStep, price, receiptLink, stamp, units, usd, utcStamp } from './display';

	export let orders: StrictOrder[];
	export let stale: boolean;

	const unresolved = (order: StrictOrder) => !['entry_refused', 'open', 'closed'].includes(order.state);
	$: pending = orders.filter(unresolved).length;
</script>

<details class="min-w-0 border-t border-sc-line text-xs leading-5" data-testid="order-history">
	<summary class="cursor-pointer py-2 text-sc-accent">
		Recent entries · {orders.length}
		{#if pending}<span class="ml-2 font-medium text-amber-400">{pending} unresolved</span>{/if}
		{#if stale} · Last received{/if}
	</summary>
	<p class="mb-1 text-sc-ink2">Latest 20 authorizations for this wallet configuration. The venue may never receive a recorded submission. Fill reports need to match the position. Original risk is shown before any releases.</p>
	<div class="max-h-80 min-w-0 overflow-y-auto tabular-nums [overflow-wrap:anywhere]">
		{#each orders as order (order.trade_id)}
			<details class="border-t border-sc-line py-1">
				<summary class="cursor-pointer py-1 text-sc-ink">
					<span class="inline-flex max-w-full flex-wrap gap-x-2 align-middle">
						<b>{order.asset} · {label(order.side)}</b>
						<span>{order.strategy_id} · {label(order.source)} · {order.book}</span>
						<span class={unresolved(order) ? 'text-amber-400' : 'text-sc-ink'}>{label(order.state)}</span>
						<span class="text-sc-ink2">{stamp(order.claimed_ms)}</span>
					</span>
				</summary>
				<div class="mb-2 rounded border border-sc-line p-2">
					<div class="mb-1 flex flex-wrap justify-between gap-1 text-sc-ink">
						<span>Trade {order.trade_id} · Original risk {usd(order.reserved_usd)}</span>
						{#if order.decision_id}
							<a class="text-sc-accent hover:underline" href={receiptLink(order.decision_id)}>Decision receipt →</a>
						{/if}
					</div>
					<ol class="grid gap-1 sm:grid-cols-2 xl:grid-cols-4">
						<li class="border-l-2 border-sc-accent pl-2">
							<b>Authorized</b>
							<p>{units(order.units)} units · Bound {price(order.worst_price)} · Stop {price(order.stop)}</p>
							<p>{utcStamp(order.claimed_ms)}</p>
						</li>
						<li class="border-l-2 pl-2 {order.confirmed_ms ? 'border-sc-accent' : 'border-sc-line2'}">
							<b>Leverage confirmed</b><p>{utcStamp(order.confirmed_ms)}</p>
						</li>
						<li class="border-l-2 pl-2 {order.submitted_ms ? 'border-sc-accent' : 'border-sc-line2'}">
							<b>Submission recorded</b>
							{#if order.submitted_ms}<p>{units(order.submitted_units)} units · Limit {price(order.price_limit)}</p>{/if}
							<p>{utcStamp(order.submitted_ms)}</p>
						</li>
						<li class="border-l-2 pl-2 {order.ack_ms || order.refused_ms ? 'border-sc-accent' : 'border-sc-line2'}">
							{#if order.refused_ms}
								<b>Refusal recorded</b><p>{utcStamp(order.refused_ms)}</p>
							{:else}
								<b>Fill reported</b>
								{#if order.ack_ms}<p>{units(order.reported_units)} units at {price(order.reported_price)}</p>{/if}
								<p>{utcStamp(order.ack_ms)}</p>
							{/if}
						</li>
					</ol>
					{#if order.ack_ms}
						<TradeTiming proof={order} exits={order.last_exit ? [order.last_exit] : []} compact />
					{/if}
					{#if unresolved(order)}<p class="mt-2 text-sc-ink">{nextStep(order.state)}</p>{/if}
				</div>
			</details>
		{/each}
	</div>
</details>
