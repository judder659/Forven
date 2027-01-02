<script lang="ts">
	import { portfolio } from '$lib/stores/portfolio';
	import { label, scanLabel, stamp, usd, viewLink, width } from './display';

	export let compact = false;
	export let alertsOnly = false;
	export let shared = false;
	export let network: string | null | undefined = null;

	$: snapshot = $portfolio.value;
	$: runtime = snapshot?.runtime;
	$: changed = [runtime?.api_matches_disk === false && 'API', runtime?.daemon_matches_disk === false && 'daemon'].filter(Boolean);
	$: mismatch = !!snapshot && !!network && network !== 'unknown' && snapshot.scope.network !== 'unknown' && snapshot.scope.network !== network;
	$: stale = $portfolio.stale || mismatch;
	$: current = !stale && snapshot?.available && snapshot.scope.network !== 'unknown' && !snapshot.reasons.length;
	$: fraction = current && snapshot?.equity_usd && Number(snapshot.equity_usd) > 0 && budget?.remaining_usd != null
		? (Number(budget.remaining_usd) * 100 / Number(snapshot.equity_usd)).toFixed(2) : null;
	$: budget = snapshot?.budget;
	$: batch = snapshot?.latest;
	$: reasons = snapshot?.reasons ?? [];
	$: issue = mismatch ? 'Account network changed.' : $portfolio.error;
</script>

{#snippet warnings()}
	{#if !stale && runtime?.scanner_receipts === false}
		<div role="alert" class="border-b border-amber-500/40 bg-amber-500/10 px-3 py-2">
			<strong>Scanner upgrade pending.</strong> The live journal shows preliminary evaluations. Check allocation receipts for final sizing refusals.
		</div>
	{/if}
	{#if !stale && changed.length}
		<div role="alert" class="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-amber-500/40 bg-amber-500/10 px-3 py-2">
			<strong class="text-sc-ink">Execution code changed since startup</strong>
			<span>Review the {changed.join(' and ')} before relying on the latest changes. Live positions may still be open.</span>
			<code class="break-all">API {runtime?.api ?? 'unknown'} · Daemon {runtime?.daemon ?? 'unknown'} · Disk {runtime?.disk ?? 'unknown'}</code>
		</div>
	{/if}
{/snippet}

{#if alertsOnly}
	{#if !$portfolio.loading && snapshot && !stale}
		{#if snapshot.entry_permission === 'held' || snapshot.exit_health === 'review'}
			<div role="alert" class="flex flex-wrap gap-x-2 text-xs text-amber-300">
				{#if snapshot.entry_permission === 'held'}<span>Entries held for review.</span>{/if}
				{#if snapshot.exit_health === 'review'}<span>Exits need review.</span>{/if}
				<a class="underline" href={viewLink('exposure')}>Review portfolio</a>
			</div>
		{/if}
		{#if budget}{@render warnings()}{/if}
	{:else if snapshot && !mismatch && (snapshot.entry_permission === 'held' || snapshot.exit_health === 'review')}
		<div role="status" class="flex flex-wrap gap-x-2 text-xs text-amber-300">
			<span>Current portfolio status unavailable.</span>
			{#if snapshot.entry_permission === 'held'}<span>Last report held entries for review.</span>{/if}
			{#if snapshot.exit_health === 'review'}<span>Last report flagged exits for review.</span>{/if}
			<a class="underline" href={viewLink('exposure')}>Review portfolio</a>
		</div>
	{/if}
{:else}
<div class="min-w-0 text-xs text-sc-ink2 {compact ? 'rounded-md border border-sc-line bg-sc-panel' : ''}" data-testid="portfolio-budget">
	{#if $portfolio.loading}
		<p role="status" class="p-3">Checking portfolio evidence…</p>
	{:else if !snapshot || mismatch}
		<div role="status" class="flex flex-wrap items-center gap-2 p-3">
			<span>{issue} Portfolio capacity and execution status unknown.</span>
			<button class="min-h-8 text-sc-accent underline" on:click={portfolio.refresh}>Retry</button>
		</div>
	{:else if budget}
		{@render warnings()}
		<div class="flex flex-wrap items-center gap-x-4 gap-y-1 px-3 py-2">
			<strong class="text-[13px] text-sc-ink">{compact ? 'Portfolio' : 'Observing'} · {snapshot.scope.network}</strong>
			<span>Wallet <b class="text-sc-ink">{snapshot.scope.wallet === 'profile' ? 'Unverified' : snapshot.scope.wallet.slice(0, 8)}</b></span>
			{#if shared}
				<span>Order checks <b class="text-sc-ink">{stale ? 'Unknown' : label(snapshot.owner)}</b></span>
				<span title="The scanner checks the account and each order separately. Passing account checks does not reserve capital.">
					Entries <b class="text-sc-ink">{stale ? 'Unknown' : snapshot.entry_permission === 'held' ? 'Held' : current && snapshot.entry_permission === 'unverified' ? 'Checked per order' : 'Unknown'}</b>
				</span>
			{:else}
				<span>Owner <b class="text-sc-ink">{stale ? 'Unknown' : label(snapshot.owner)}</b></span>
				<span>Entries <b class="text-sc-ink">{stale ? 'Unknown' : label(snapshot.entry_permission)}</b></span>
			{/if}
			<span>Exits <b class="text-sc-ink">{stale ? 'Unknown' : label(snapshot.exit_health)}</b></span>
			{#if !compact && !changed.length}
				<span>Startup code <b class="text-sc-ink">{!stale && runtime?.api_matches_disk && runtime?.daemon_matches_disk
					? 'Matches disk' : 'Unverified'}</b></span>
			{/if}
			<span>{stale ? 'Last received' : 'As of'} {stamp(snapshot.as_of_ms)}</span>
			{#if compact}<a class="ml-auto inline-flex min-h-8 items-center text-sc-accent hover:underline" href={viewLink('exposure')}>Inspect portfolio →</a>{/if}
		</div>
		{#if stale || reasons.length}
			<div role="status" class="flex flex-wrap items-center gap-x-3 border-y border-sc-line bg-amber-500/5 px-3 py-1.5">
				{#if stale}
					<strong>{issue} Showing the last received values. Current status unknown.</strong>
					<button class="min-h-8 text-sc-accent underline" on:click={portfolio.refresh}>Refresh</button>
				{:else}
					<span class="font-semibold text-sc-ink">Headroom unavailable</span>
					{#each reasons as key}<span>{label(key)}</span>{/each}
				{/if}
			</div>
		{/if}
		{#if shared}
			<div class="flex flex-wrap items-center gap-x-4 gap-y-1 px-3 pb-2 tabular-nums" data-testid="pool-stop-detail">
				<span>Entry to strategy stops <b class="text-sc-ink">{usd(current ? budget.open_usd : null)}</b></span>
				<span>Pending <b class="text-sc-ink">{usd(current ? budget.reserved_usd : null)}</b></span>
				<span>New orders use stressed loss, including gaps, slippage and costs.</span>
				<a class="ml-auto text-sc-accent hover:underline" href={viewLink('decisions', batch ? { batch_id: batch.batch_id } : {})}>
					Last scan {batch ? stamp(batch.as_of_ms) : ''} · {scanLabel(batch ?? null)} →
				</a>
			</div>
		{:else}
		<div class="flex flex-wrap items-center gap-x-5 gap-y-2 px-3 pb-3 pt-1.5">
			<div class="min-w-0 flex-[1_1_17rem]">
				<div class="flex flex-wrap gap-x-4 gap-y-1 tabular-nums">
					<span>Open <b class="text-sc-ink">{usd(budget.open_usd)}</b></span>
					<span>Pending <b class="text-sc-ink">{usd(budget.reserved_usd)}</b></span>
					<span class="ml-auto">Stop limit <b class="text-sc-ink">{usd(budget.limit_usd)}</b></span>
				</div>
				{#if budget.utilization !== null && budget.limit_usd}
					<div aria-hidden="true" class="mt-2 flex h-1.5 overflow-hidden rounded-sm bg-sc-line2">
						<i class="h-full shrink-0 bg-sc-accent" style:width={width(budget.open_usd, budget.limit_usd)}></i>
						<i class="h-full shrink-0 bg-amber-400" style:width={width(budget.reserved_usd, budget.limit_usd)}></i>
					</div>
				{/if}
			</div>
			<div><span class="block">Stop budget left</span><b data-testid="portfolio-room" class="text-sm tabular-nums text-sc-ink">{usd(current ? budget.remaining_usd : null)}</b>{#if fraction}<span> · {fraction}% of equity</span>{/if}</div>
			<div><span class="block">Probation risk included</span><b class="text-sm tabular-nums text-sc-ink">{usd(budget.probation_usd)}</b></div>
			<a href={viewLink('decisions', batch ? { batch_id: batch.batch_id } : {})} class="ml-auto min-w-0 text-sc-accent hover:underline">
				<span class="block text-sc-ink2">Last scan {batch ? stamp(batch.as_of_ms) : ''}</span>
				<b>{scanLabel(batch ?? null)} →</b>
			</a>
		</div>
		{/if}
	{/if}
</div>
{/if}
