<script lang="ts">
	import RiskOverview from '$lib/components/risk/RiskOverview.svelte';
	import RiskActivity from '$lib/components/risk/RiskActivity.svelte';
	import { distribution, type Section } from '$lib/components/risk/overview';
	import type { Venue } from '$lib/api/exchangeAccount';
	import { observeAccount, verifiedUpgrade } from '$lib/stores/exchangeAccount';
	import UpgradeReview from './UpgradeReview.svelte';
	import EngineReviewLink from '$lib/components/lifecycle/EngineReviewLink.svelte';
	import { stamp, price, units, usd } from './display';

	export let network: Venue;
	export let desk = false;
	export let compact = false;
	export let alertsOnly = false;
	export let riskSection: Section | 'all' = 'all';
	export let asset = '';
	$: full = riskSection === 'all';
	let expanded = false;
	const account = observeAccount(network);
	const pnlColor = (value: string) => Number(value) === 0 ? 'text-sc-ink2' :
		Number(value) < 0 ? 'text-orange-300' : 'text-emerald-300';
	$: view = $account.view;
	$: review = verifiedUpgrade(view);
	$: exposure = !!(view?.positions?.length || view?.orders?.length);
	$: show = !alertsOnly && (!compact || expanded);
	$: unknown = !view && $account.busy ? 'Checking…' : 'Unavailable';
	$: partial = !!view && [view.cash,view.positions,view.orders,view.fills].some(item => item === null);
</script>

{#if alertsOnly}
	{#if exposure}
		<p class="text-xs text-amber-300" role="alert">Hyperliquid reports exposure. Check positions and orders directly at the exchange. This desk is read only.</p>
	{:else if partial || $account.issue}
		<p class="text-xs text-amber-300" role="status">{$account.issue || 'Partial exchange data.'} Check Desk controls for account details.</p>
	{/if}
{:else if compact}
	<div class="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 text-xs tabular-nums" data-testid="desk-exchange-strip">
		<div class="flex flex-wrap items-center gap-2">
			<b class="text-[13px] text-sc-ink">Shared capital</b>
			<span class="rounded border border-amber-700/60 px-1.5 py-0.5 font-medium text-amber-300">Order submission disabled</span>
		</div>
		{#if view}
			{#if review}
				<span class="text-sc-ink2">{review.matched}/{review.strategy_count} prior admissions matched</span>
				{#if review.blockers.includes('account_mode_unsupported')}<span class="text-amber-300">Account mode unsupported</span>
				{:else if review.blockers.includes('unified_proof_required')}<span class="text-amber-300">Unified account · verification pending</span>{/if}
			{/if}
			<span class={partial ? 'text-amber-300' : 'text-sc-ink2'}>{partial?'Partial data':'Hyperliquid'} · {stamp(view.observed_ms)}</span>
			{#if view.cash}<span><b class="text-sc-ink">{usd(view.cash.total)}</b> USDC</span>{:else}<span class="text-amber-300">USDC unavailable</span>{/if}
			<span class={view.positions?.length===0?'text-sc-ink2':'text-amber-300'}>{view.positions?`${view.positions.length} positions`:'Positions unverified'}</span>
			<span class={view.orders?.length===0?'text-sc-ink2':'text-amber-300'}>{view.orders?`${view.orders.length} orders`:'Orders unverified'}</span>
		{:else}
			<span class="text-amber-300" role="status">{$account.issue || 'Checking exchange…'}</span>
		{/if}
		<EngineReviewLink />
		<button type="button" class="ml-auto inline-flex min-h-8 items-center gap-2 text-sc-accent hover:underline" aria-expanded={expanded} on:click={() => expanded=!expanded}>
			Exchange details {expanded ? '▴' : '▾'}
		</button>
	</div>
	{#if exposure && !expanded}
		<p class="text-amber-300" role="alert">Hyperliquid reports exposure. Review Exchange details and manage positions and orders directly at the exchange.</p>
	{/if}
{/if}

{#if show}
<header class="flex min-w-0 flex-wrap items-center justify-between gap-3">
	<div class="grid gap-1.5">
		<div class="flex flex-wrap items-center gap-x-3 gap-y-1">
			<h2 class="text-lg font-semibold text-sc-ink">Hyperliquid</h2>
			<span class="rounded border border-sc-line2 px-2 py-0.5 text-xs font-medium {network==='mainnet'?'text-orange-300':'text-sc-accent'}">
				{network === 'mainnet' ? 'Mainnet · real money' : 'Testnet · test funds'}
			</span>
			<span class="text-xs">Main wallet · Read only</span>
		</div>
		<p class="flex items-center gap-2 text-xs tabular-nums" role="status">
			<span class="inline-block h-1.5 w-1.5 shrink-0 rounded-full {view && !partial ? 'bg-emerald-400' : 'bg-amber-400'}"></span>
			{#if view}
				{partial ? 'Partial exchange data' : 'Exchange checked'} · {stamp(view.observed_ms)}
			{:else if $account.issue}
				<span class="text-amber-300">{$account.issue}</span>
			{:else}
				Reading account from Hyperliquid…
			{/if}
		</p>
	</div>
	<div class="flex flex-wrap items-center gap-4">
		{#if !compact}<EngineReviewLink />{/if}
		<a class="inline-flex min-h-10 items-center text-sc-accent hover:underline" href={desk?'/risk?scope=live&portfolio=pool#portfolio':'/live-trades'}>
			{desk ? 'Portfolio risk' : 'Live trades'} →
		</a>
		<button class="terminal-button min-h-10 px-3" type="button" on:click={account.refresh} disabled={$account.busy}>
			{$account.busy ? 'Refreshing…' : 'Refresh'}
		</button>
	</div>
</header>

{#if (full || riskSection === 'safeguards') && review && view}<UpgradeReview {review} {network} accountTag={view.account_tag} mode={view.account_mode} />{/if}

{#if full}
<div class="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-sc-line bg-sc-line tabular-nums lg:grid-cols-4">
	<div class="bg-sc-panel2 p-3 md:p-4">
		<span class="metric">USDC balance</span>
		<strong>{view?.cash ? usd(view.cash.total) : unknown}</strong>
		{#if view?.cash}<span class="text-xs">{usd(view.cash.hold)} on hold</span>{/if}
	</div>
	<div class="bg-sc-panel2 p-3 md:p-4">
		<span class="metric">Margin used</span>
		<strong>{view?.margin != null ? usd(view.margin) : unknown}</strong>
		<span class="text-xs">Perpetuals</span>
	</div>
	<div class="bg-sc-panel2 p-3 md:p-4">
		<span class="metric">Open positions</span>
		<strong>{view?.positions?.length ?? unknown}</strong>
		<span class="text-xs">Net by asset</span>
	</div>
	<div class="bg-sc-panel2 p-3 md:p-4">
		<span class="metric">Open orders</span>
		<strong>{view?.orders?.length ?? unknown}</strong>
		<span class="text-xs">Including triggers</span>
	</div>
</div>

{/if}
<div class="flex flex-wrap items-center justify-between gap-x-5 gap-y-2 rounded-md border border-sc-line2 bg-sc-panel2 px-4 py-3">
	<div class="grid gap-1">
		<div class="flex flex-wrap items-center gap-2">
			<h3>Shared capital</h3>
			<span class="text-xs font-medium text-amber-300">Order submission disabled</span>
		</div>
		<p>Forven can read this account. The new engine has no active trading connection here. Resetting the halt won’t enable orders.</p>
	</div>
	<a href="/paper-trades" class="inline-flex min-h-9 items-center text-sc-accent hover:underline">Paper trades →</a>
</div>

{#if view && (view.positions?.length || view.orders?.length)}
	<p class="rounded-md border border-amber-800 px-3 py-2 text-amber-200" role="alert">
		Exposure detected. Check positions, orders and stops directly on Hyperliquid. This desk cannot manage them.
	</p>
{/if}

{#if riskSection === 'overview'}
	<RiskOverview scope="live" slices={distribution((view?.positions ?? []).map(p => ({asset:p.asset, risk:Number(p.value)})))}
		positions={view?.positions?.length} readings={[]} exchange={view} showLimits={false} signed={false} limitsNote=""
		unavailable={view?.positions ? '' : 'Current positions unverified.'} />
	<RiskActivity scope="live" compact stale={!view?.fills} events={(view?.fills ?? []).map(f => ({
		name:f.asset + ' · ' + f.direction, time:f.at_ms, description:units(f.units) + ' at ' + price(f.price), kind:'trend'
	}))} />
{/if}
{#if full || riskSection === 'exposure'}
{#if asset}<a class="text-sc-accent" href="/risk?scope=live&section=exposure">Showing {asset} positions · View all assets →</a>{/if}
<div class="grid min-w-0 gap-3 lg:grid-cols-2">
	<section class="min-w-0 rounded-md border border-sc-line" aria-label="Exchange positions">
		<h3 class="border-b border-sc-line px-4 py-2.5">Positions</h3>
		{#if view?.positions?.length}
			<div class="overflow-x-auto">
				<table>
					<thead><tr><th>Asset</th><th>Size</th><th>Entry</th><th>Value</th><th>Open P&amp;L</th></tr></thead>
					<tbody>
						{#each view.positions.filter(p => !asset || p.asset === asset) as pos}
							<tr><td class="font-semibold text-sc-ink">{pos.asset} <span class="capitalize {pos.side==='long'?'text-emerald-300':'text-orange-300'}">{pos.side}</span></td>
								<td>{units(pos.units)}</td><td>{price(pos.entry)}</td><td>{usd(pos.value)}</td>
								<td class={pnlColor(pos.unrealized)}>{usd(pos.unrealized)}</td></tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else}
			<p class="px-4 py-3" class:text-amber-300={!!view && !view.positions}>
				{view?.positions ? 'No open positions' : view ? 'Position data unavailable' : unknown}
			</p>
		{/if}
	</section>
	<section class="min-w-0 rounded-md border border-sc-line" aria-label="Exchange orders">
		<h3 class="border-b border-sc-line px-4 py-2.5">Orders</h3>
		{#if view?.orders?.length}
			<div class="overflow-x-auto">
				<table>
					<thead><tr><th>Asset</th><th>Size</th><th>Limit</th><th>Trigger</th><th>Reduce only</th></tr></thead>
					<tbody>
						{#each view.orders as order}
							<tr><td class="font-semibold text-sc-ink">{order.asset} <span class="capitalize {order.side==='buy'?'text-emerald-300':'text-orange-300'}">{order.side}</span></td>
								<td>{units(order.units)}</td><td>{price(order.limit)}</td>
								<td>{order.trigger ? price(order.trigger) : '—'}</td><td>{order.reduce_only ? 'Yes' : 'No'}</td></tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else}
			<p class="px-4 py-3" class:text-amber-300={!!view && !view.orders}>
				{view?.orders ? 'No open orders' : view ? 'Order data unavailable' : unknown}
			</p>
		{/if}
	</section>
</div>

{/if}
{#if full || riskSection === 'activity'}
<section class="min-w-0 overflow-hidden rounded-md border border-sc-line" aria-label="Recent fills">
	<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line px-4 py-2">
		<div class="flex flex-wrap items-center gap-x-3"><h3>Recent fills</h3><span class="text-xs">Last 24 hours · latest 12</span></div>
		<a href="/all-trades" class="inline-flex min-h-8 items-center text-sc-accent hover:underline">All trades →</a>
	</div>
	{#if view?.fills?.length}
		<div class="hidden overflow-x-auto md:block">
			<table>
				<thead>
					<tr><th>Local time</th><th>Asset</th><th>Action</th><th>Quantity</th><th>Fill price</th><th>Fee</th><th>Realized P&amp;L¹</th></tr>
				</thead>
				<tbody>
					{#each view.fills as fill}
						<tr><td>{stamp(fill.at_ms)}</td><td class="font-semibold text-sc-ink">{fill.asset}</td><td>{fill.direction}</td>
							<td>{units(fill.units)}</td><td>{price(fill.price)}</td>
							<td>{units(fill.fee)} {fill.token}</td><td class={pnlColor(fill.realized)}>{usd(fill.realized)}</td></tr>
					{/each}
				</tbody>
			</table>
		</div>
		<div class="grid divide-y divide-sc-line tabular-nums md:hidden">
			{#each view.fills as fill}
				<div class="grid gap-1.5 px-3 py-3">
					<div class="flex justify-between gap-2"><b class="text-sc-ink">{fill.asset} · {fill.direction}</b>
						<span class={pnlColor(fill.realized)}>{usd(fill.realized)}</span></div>
					<div class="flex flex-wrap justify-between gap-x-2 text-xs">
						<span>{units(fill.units)} at {price(fill.price)}</span><span>Fee {units(fill.fee)} {fill.token}</span>
					</div>
					<span class="text-xs">{stamp(fill.at_ms)}</span>
				</div>
			{/each}
		</div>
		<p class="border-t border-sc-line px-4 py-2.5 text-xs"><span class="hidden md:inline">¹ </span>Realized P&amp;L is shown before fees. A single exchange fill can close several strategy positions.</p>
	{:else}
		<p class="px-4 py-4" class:text-amber-300={!!view && !view.fills}>
			{view?.fills ? 'No fills in the last 24 hours' : view ? 'Fill history unavailable' : unknown}
		</p>
	{/if}
</section>
{/if}

{/if}

<style>
	.metric { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: .055em; font-weight: 600; }
	strong { display: block; margin-block: .25rem; font-size: clamp(.94rem, 2.5vw, 1.35rem); color: #f1f5fc; line-height: 1.3; }
	h3 { font-size: .91rem; font-weight: 600; color: #f1f5fc; }
	table { width: 100%; font-variant-numeric: tabular-nums; white-space: nowrap; }
	th,td { text-align: right; padding: .57rem .8rem; }
	th:first-child,td:first-child { text-align: left; padding-left: 1rem; }
	th:last-child,td:last-child { padding-right: 1rem; }
	th { font-weight: 500; font-size: .75rem; }
	tbody tr { border-top: 1px solid  #253246; }
	tr:hover { background-color: #182131; }
</style>
