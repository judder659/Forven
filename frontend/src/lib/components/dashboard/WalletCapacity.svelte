<script lang="ts">
	import type { ForvenRiskStatus } from '$lib/api';
	import type { LiveCapacityReport } from '$lib/api/dashboard';
	import { finite, formatUsd, formatPct, meterTone } from '$lib/utils/liveDashboard';
	import { plural } from '$lib/utils/agentsHub/format';

	export let budget: ForvenRiskStatus['portfolio_budget_live'] | null = null;
	export let capacity: LiveCapacityReport | null = null;

	function share(used: number | null, limit: number | null) {
		return used !== null && limit !== null && limit > 0 ? Math.abs(used) / limit : null;
	}

	// Live netting uses dynamic slots. The all-at-once scenario doesn't apply.
	$: worstCase = new Map((capacity?.netting ? [] : capacity?.wallets ?? []).map(wallet => [wallet.wallet, wallet]));
	$: wallets = Object.entries(budget?.per_book ?? {}).map(([label, book]) => {
		const used = finite(book.margin_usd);
		const limit = finite(book.limit_usd);
		const worst = worstCase.get(label);
		return {
			label, used, limit, fraction: share(used, limit),
			positions: finite(book.positions),
			worstMargin: finite(worst?.worst_case_margin_usd),
			overCapacity: Boolean(worst?.over_capacity),
		};
	});
	$: assets = Object.entries(budget?.per_asset ?? {}).map(([asset, entry]) => {
		const net = finite(entry.net_notional_usd);
		const limit = finite(entry.limit_usd);
		return { asset, net, limit, fraction: share(net, limit) };
	}).sort((a, b) => (b.fraction ?? -1) - (a.fraction ?? -1));
</script>

{#snippet gauge(fraction: number | null)}
	{#if fraction !== null}
		<div class="meter">
			<div class="track" aria-hidden="true">
				<i class={meterTone(fraction)} style:width={Math.min(fraction, 1) * 100 + '%'}></i>
			</div>
			<span class:over={fraction > 1}>{formatPct(fraction)}</span>
		</div>
	{/if}
{/snippet}

<section aria-label="Wallet capacity and exposure" data-testid="wallet-capacity">
	<header>
		<h2>Wallet capacity &amp; exposure</h2>
		<a href="/risk">Risk →</a>
	</header>
	{#if !budget || budget.available === false || budget.equity_available === false}
		<p class="unavailable">Wallet capacity unavailable. {budget?.unavailable_reason || ''}</p>
	{:else}
		<div class="columns">
			<div class="panel">
				<h3>Wallet margin</h3>
				<p>Used margin against each wallet’s limit.</p>
				{#if capacity && capacity.capacity_scale < 1}
					<p class="over">Live sizes at {formatPct(capacity.capacity_scale)} of the full allocation.</p>
				{/if}
				{#each wallets as wallet (wallet.label)}
					<div class="item">
						<div class="row">
							<div><strong>{wallet.label}</strong>
								{#if wallet.positions !== null} · {plural(wallet.positions, 'position')}{/if}
							</div>
							<span><strong>{formatUsd(wallet.used)}</strong> / {formatUsd(wallet.limit)}</span>
						</div>
						{@render gauge(wallet.fraction)}
						{#if wallet.worstMargin !== null}
							<p class:over={wallet.overCapacity}>All strategies at once · worst case {formatUsd(wallet.worstMargin)} of {formatUsd(wallet.limit)}{wallet.overCapacity ? ' — over the limit' : ''}</p>
						{/if}
					</div>
				{:else}
					<p class="item">No live wallets reported.</p>
				{/each}
			</div>
			<div class="panel">
				<h3>Asset exposure</h3>
				<p>Net notional against each asset’s limit.</p>
				{#each assets as row (row.asset)}
					<div class="item">
						<div class="row">
							<div><strong>{row.asset}</strong>
								{#if row.net !== null}
									<span class="side" class:long={row.net > 0} class:short={row.net < 0}>
										{row.net > 0 ? 'net long' : row.net < 0 ? 'net short' : 'flat'}
									</span>
								{/if}
							</div>
							<span><strong>{formatUsd(row.net === null ? null : Math.abs(row.net))}</strong> / {formatUsd(row.limit)}</span>
						</div>
						{@render gauge(row.fraction)}
					</div>
				{:else}
					<p class="item">{budget.per_asset ? 'No open live exposure.' : 'Asset exposure unavailable.'}</p>
				{/each}
			</div>
		</div>
	{/if}
</section>

<style>
	section {
		container-type: inline-size;
		--pad: clamp(14px,1.6vw,20px);
		background: #101824;
		border: 1px solid #253146;
		border-radius: 14px;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	header, .row, .meter { display: flex; align-items: center; justify-content: space-between; gap: 6px 12px; flex-wrap: wrap; }
	header { padding: 15px var(--pad); border-bottom: 1px solid #253146; }
	h2, h3, strong { font-weight: 600; color: #e9f1fe; }
	h2 { font-size: 16px; }
	h3, strong { font-size: 14px; }
	a { color: #8dbfff; }
	a:hover { color: #c7e2ff; }
	.columns { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); }
	.panel, .unavailable { padding: var(--pad); }
	.panel + .panel { border-left: 1px solid #253146; }
	.item { margin-top: 14px; padding-top: 13px; border-top: 1px solid #253146; }
	.meter { margin-top: 6px; font-size: 12px; }
	.track { flex: 1; height: 7px; border-radius: 4px; background: #263448; overflow: hidden; }
	.track i { display: block; height: 100%; border-radius: inherit; }
	.item p { margin-top: 6px; }
	.side { font-size: 12px; margin-left: 5px; }
	.long { color: #59dabc; }
	.short { color: #ff99a6; }
	.over { color: #efbc77; }
	@container (max-width: 710px) {
		.columns { grid-template-columns: minmax(0,1fr); }
		.panel + .panel { border-left: 0; border-top: 1px solid #253146; }
	}
</style>
