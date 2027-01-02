<script lang="ts">
	import { usd, width } from '$lib/components/portfolio/display';
	import { amount, type Budget } from './overview';

	export let budget: Budget;
	export let canAdjustLimits: boolean;
	export let requestLimit: (kind: 'cap' | 'clear', strategy: string, current?: number) => void;
	export let retry: () => void;

	$: pool = budget.shared_pool;
	$: pooled = budget.allocator === 'pool' || pool?.active;
	$: slice = budget.capital_slice;
	$: missing = slice && !slice.slice_usd ? budget.ceilings_missing ?? [] : [];
	$: wallets = Object.entries(budget.per_book ?? {});
	$: groups = Object.entries(budget.per_group ?? {});
	$: assets = Object.entries(budget.per_asset ?? {});
	$: sizing = budget.strategy_sizing ?? [];
	$: used = pooled ? pool?.normal_risk_used_usd ?? pool?.total_risk_used_usd : budget.total_open_risk_usd;
	$: cap = budget.total_open_risk_limit_usd;
</script>

<section id="budget" class="min-w-0 scroll-mt-4 space-y-4 rounded-xl border border-sc-line bg-sc-panel p-[var(--space)]">
	<div class="flex flex-wrap items-center gap-3">
		<h2 class="mr-auto text-[15px] font-semibold text-sc-ink">Live Portfolio Budget</h2>
		<span class="rounded-full border px-2 py-0.5 text-[11px] font-medium {budget.enabled ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300' : 'border-amber-500/35 bg-amber-500/10 text-amber-300'}">
			{budget.enabled ? 'Enforcing' : budget.enabled === false ? 'Disabled' : 'Unverified'}
		</span>
		<a href="/settings#trading/risk.live_max_total_open_risk_pct" class="text-xs font-medium text-sc-accent hover:underline">Edit caps →</a>
	</div>
	<p class="text-xs text-sc-ink3">Every new live trade is checked against your total risk budget, strategy size caps, and grouped exposure. Paper trades are kept separate.</p>
	{#if budget.ceiling_error}
		<p class="text-red-300" role="alert">{budget.ceiling_error} <button class="underline" on:click={retry}>Retry</button></p>
	{/if}
	{#if !budget.equity_available}
		<p class="text-red-300">Equity unavailable. New live positions are blocked until the balance is verified.</p>
	{/if}
	{#if budget.stops_missing}
		<p class="text-amber-300">Missing stops on {budget.stops_missing} positions. The budget counts 3% of each position’s value as risk.</p>
	{/if}
	{#if missing.length}
		<p class="text-amber-300">Only account-wide caps apply to {missing.length} strategies without a known share or ceiling.</p>
		<div class="flex flex-wrap gap-2">
			{#each missing as id}
				<button class="terminal-button" disabled={!canAdjustLimits} on:click={() => requestLimit('cap', id)}>Set ceiling for {id}</button>
			{/each}
		</div>
	{/if}
	<div class="space-y-2">
		<div class="pair">
			<span>{pooled ? 'Stressed loss including gaps, slippage and costs' : 'Total open risk at stops'}</span>
			<strong>{usd(used)} / {usd(cap)}
				{#if budget.limits_pct?.live_max_total_open_risk_pct} · {budget.limits_pct.live_max_total_open_risk_pct}% of equity{/if}
			</strong>
		</div>
		{#if amount(used) && cap && cap > 0}
			<div class="track"><div class={used >= cap ? 'bg-red-400' : used / cap >= .75 ? 'bg-amber-400' : 'bg-sc-accent'} style:width={width(used, cap)}></div></div>
		{/if}
		{#if pooled}
			<div class="pair"><span>Normal stop risk</span><span>{usd(pool?.normal_risk_used_usd ?? budget.total_open_risk_usd)} / {usd(cap)}</span></div>
			<div class="pair"><span>Emergency crash risk</span><span>{usd(pool?.emergency_risk_used_usd)} / {usd(pool?.emergency_risk_limit_usd)}</span></div>
			<div class="pair"><span>Remaining room · {pool?.limiting_budget || 'normal'}</span><span>{usd(pool?.normal_room_usd)}</span></div>
		{/if}
	</div>
	{#if sizing.length}
		<div class="border-t border-sc-line pt-4">
			<div class="pair">
				<h3>Per-strategy max size</h3>
				{#if slice?.slice_usd}<span class="text-xs text-sc-ink3">Auto split: {usd(slice.slice_usd)} each ({slice.cohort_size} strategies)</span>{/if}
			</div>
			<p class="my-2 text-xs text-sc-ink3">By default, strategies share your balance evenly. Set a custom cap anytime to keep a strategy smaller (a manual cap can only lower the auto split).</p>
			<div class="max-h-80 divide-y divide-sc-line overflow-auto">
				{#each sizing as row}
					{@const manual = row.mode === 'manual'}
					<div class="pair py-2">
						<div>
							<a class="font-plex-mono text-sc-accent hover:underline" href={'/lab/strategy/'+encodeURIComponent(row.strategy_id)}>{row.strategy_id}</a>
							{#if row.stage} · {row.stage === 'live_graduated' ? 'Live' : row.stage}{/if}
							<p>{manual ? 'Manual' : 'System'} · {usd(row.effective_usd)} max position
								{#if manual && row.slice_usd} · System share {usd(row.slice_usd)}{/if}
							</p>
						</div>
						<div class="flex flex-wrap gap-2">
							{#if manual}
								<button class="terminal-button" disabled={!canAdjustLimits} on:click={() => requestLimit('clear',row.strategy_id,row.manual_usd ?? undefined)}>Use system</button>
							{/if}
							<button class="terminal-button" disabled={!canAdjustLimits} on:click={() => requestLimit('cap',row.strategy_id,row.manual_usd ?? undefined)}>
								{manual ? 'Edit' : 'Set my own'}
							</button>
						</div>
					</div>
				{/each}
			</div>
			{#if !canAdjustLimits}<a href="/settings#trading" class="text-sc-accent">Verify a live wallet to adjust caps →</a>{/if}
		</div>
	{/if}
	{#if wallets.length}
		<h3>Margin by wallet</h3>
		{#each wallets as [name, wallet]}
			<div>
				<div class="pair">
					<span>{name} · {usd(wallet.equity_usd)} equity · {wallet.positions ?? 'Unknown'} positions</span>
					<span>{usd(wallet.margin_usd)} / {usd(wallet.limit_usd)}</span>
				</div>
				{#if amount(wallet.margin_usd) && wallet.limit_usd && wallet.limit_usd > 0}
					<div class="track"><div class={wallet.margin_usd >= wallet.limit_usd ? 'bg-red-400' : wallet.margin_usd >= .75 * wallet.limit_usd ? 'bg-amber-400' : 'bg-sc-accent'}
						style:width={width(wallet.margin_usd, wallet.limit_usd)}></div></div>
				{/if}
			</div>
		{/each}
	{/if}
	{#if groups.length}
		<h3>Net exposure by correlated group</h3>
		{#each groups as [name, group]}
			<div>
				<div class="pair">
					<span>{name} · {group.positions ?? 'Unknown'} positions</span>
					<span>{group.net_notional_usd == null ? 'Unknown' : group.net_notional_usd < 0 ? 'Short' : 'Long'} {usd(group.net_notional_usd)} / {usd(group.limit_usd)}</span>
				</div>
				{#if group.net_notional_usd != null && group.limit_usd && group.limit_usd > 0}
					{@const net = Math.abs(group.net_notional_usd)}
					<div class="track"><div class={net >= group.limit_usd ? 'bg-red-400' : net >= .75 * group.limit_usd ? 'bg-amber-400' : 'bg-sc-accent'}
						style:width={width(net, group.limit_usd)}></div></div>
				{/if}
			</div>
		{/each}
	{/if}
	{#if assets.length}
		<h3>Exposure by asset</h3>
		{#each assets as [name, item]}
			<div class="pair">
				<span>{name} · {item.positions ?? 'Unknown'} positions</span>
				<span>{usd(item.net_notional_usd)} net · {usd(item.risk_usd)} risk</span>
			</div>
		{/each}
	{/if}
</section>

<style lang="postcss">
	h3 { @apply font-semibold text-sc-ink }
	.pair { @apply flex flex-wrap items-center justify-between gap-2 text-sc-ink2 }
	.track { @apply mt-2 h-1.5 overflow-hidden rounded-full bg-sc-line2 }
	.track div { @apply h-full rounded-full }
</style>
