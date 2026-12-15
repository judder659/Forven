<script lang="ts">
	/**
	 * Open real-money positions only (execution_type === 'live'), marked to the
	 * live tick price. Stop, risk and wallet come from the live budget snapshot.
	 */
	import type { ForvenRiskStatus, ForvenTrade } from '$lib/api';
	import { livePrice, liveUnrealizedUsd } from '$lib/utils/livePnl';
	import { finite, formatAge, formatPrice, formatUsd, pnlTone } from '$lib/utils/liveDashboard';

	type BudgetPosition = NonNullable<NonNullable<ForvenRiskStatus['portfolio_budget_live']>['positions']>[number];

	export let trades: ForvenTrade[] = [];
	export let prices: Record<string, number> = {};
	export let budgetPositions: BudgetPosition[] = [];
	export let now = Date.now();

	let detailed = false;
	$: budgetById = new Map(budgetPositions.map((position) => [String(position.trade_id ?? ''), position]));
	$: rows = trades.map((trade) => {
		const budget = budgetById.get(String(trade.id ?? ''));
		const entry = finite(trade.fill_entry_price) ?? finite(trade.entry_price);
		const mark = livePrice(trade.asset, prices);
		const size = finite(trade.size);
		const stop = finite(budget?.stop_price);
		const direction = String(trade.direction ?? 'long').toLowerCase();
		const stopDistance = stop !== null && mark ? ((direction === 'short' ? stop - mark : mark - stop) / mark) : null;
		const strategyId = String(trade.strategy_id ?? trade.strategy ?? '');
		return {
			id: String(trade.id ?? ''),
			asset: String(trade.asset ?? '—'),
			direction,
			strategyId,
			isBot: strategyId.startsWith('bot:'),
			entry,
			mark,
			pnl: liveUnrealizedUsd(trade, prices),
			notional: size !== null && mark !== null ? Math.abs(size * mark) : finite(budget?.notional_usd),
			leverage: finite(trade.leverage),
			stop,
			stopDistance,
			risk: finite(budget?.risk_usd),
			book: budget?.book ?? null,
			openedAt: trade.opened_at ?? null,
		};
	});
	$: priced = rows.filter(row => row.pnl !== null);
	$: totalPnl = priced.length ? priced.reduce((sum, row) => sum + (row.pnl ?? 0), 0) : null;
</script>

<div class="rounded-xl border border-sc-line bg-sc-panel" data-testid="live-positions">
	<div class="flex flex-wrap items-center justify-between gap-2 px-4 py-4">
		<h2 class="text-[15px] font-semibold text-sc-ink">
			Live positions <span class="text-sc-ink3">({rows.length})</span>
		</h2>
		<div class="flex flex-wrap items-center gap-4 text-[13px] font-medium">
			{#if rows.length > 0}
				<span class="text-sc-ink3">Unrealized <span class="font-mono {pnlTone(totalPnl)}">{formatUsd(totalPnl, true)}</span>
					{#if priced.length < rows.length} · {priced.length}/{rows.length} priced{/if}
				</span>
				<button type="button" class="text-sc-accent hover:underline" aria-pressed={detailed} on:click={() => detailed = !detailed}>{detailed ? 'Fewer columns' : 'More columns'}</button>
			{/if}
			<a href="/live-trades" class="text-sc-accent hover:text-sc-ink">Live trades →</a>
		</div>
	</div>
	{#if rows.length === 0}
		<div class="px-3 py-4 text-xs text-sc-ink3">No open live positions.</div>
	{:else}
		<div class="max-h-[340px] overflow-auto">
			<table class="w-full text-left text-[13px] tabular-nums">
				<thead class="sticky top-0 bg-sc-panel2">
					<tr class="border-b border-sc-line text-xs font-medium text-sc-ink3">
						<th class="px-3 py-1.5 font-medium">Position</th>
						<th class:hidden={!detailed} class="px-3 py-1.5 font-medium sm:!table-cell">Strategy</th>
						<th class="px-3 py-1.5 text-right font-medium">{detailed ? 'Entry → mark' : 'Mark'}</th>
						<th class="px-3 py-1.5 text-right font-medium">Unrealized</th>
						<th class="px-3 py-1.5 text-right font-medium">Stop</th>
						{#if detailed}
						<th class="px-3 py-1.5 text-right font-medium">Notional</th>
						<th class="px-3 py-1.5 font-medium">Wallet</th>
						<th class="px-3 py-1.5 text-right font-medium">Age</th>
						{/if}
					</tr>
				</thead>
				<tbody class="divide-y divide-sc-line">
					{#each rows as row (row.id)}
						<tr class="hover:bg-sc-panel2">
							<td class="px-4 py-3 whitespace-nowrap">
								<span class="font-bold text-sc-ink">{row.asset}</span>
								<span class="ml-1 px-1 text-xs font-normal capitalize {row.direction === 'short' ? 'text-red-300' : 'text-emerald-300'}">
									{row.direction}
								</span>
							</td>
							<td class:hidden={!detailed} class="px-4 py-3 whitespace-nowrap sm:!table-cell">
								{#if row.isBot}
									<a href="/bot-factory" class="text-sc-ink2 hover:text-sc-ink">Bot</a>
								{:else}
									<a href={`/live-trades?select=${encodeURIComponent(row.strategyId)}`} class="text-sc-ink2 hover:text-sc-ink">{row.strategyId || '—'}</a>
								{/if}
							</td>
							<td class="px-4 py-3 text-right tabular-nums whitespace-nowrap text-sc-ink2">
								{#if detailed}{formatPrice(row.entry)} → {/if}{formatPrice(row.mark)}
							</td>
							<td class="px-4 py-3 text-right tabular-nums font-bold {pnlTone(row.pnl)}">{formatUsd(row.pnl, true)}</td>
							<td class="px-4 py-3 text-right tabular-nums whitespace-nowrap">
								{#if row.stop === null}
									<span class="font-bold text-red-400">none</span>
								{:else}
									<span class="text-sc-ink2">{formatPrice(row.stop)}</span>
									{#if detailed && row.stopDistance !== null}
										<span class="text-sc-ink3"> ({(row.stopDistance * 100).toFixed(1)}%)</span>
									{/if}
								{/if}
							</td>
						{#if detailed}
							<td class="px-4 py-3 text-right tabular-nums whitespace-nowrap text-sc-ink2">
								{formatUsd(row.notional)}{#if row.leverage}<span class="ml-1 text-sc-ink3">· {row.leverage}x</span>{/if}
							</td>
							<td class="px-4 py-3 text-sc-ink2">{row.book ?? '—'}</td>
							<td class="px-4 py-3 text-right text-sc-ink2">{formatAge(row.openedAt, now) || '—'}</td>
						{/if}
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</div>
