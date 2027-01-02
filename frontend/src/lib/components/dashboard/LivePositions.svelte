<script lang="ts">
	import type { ForvenRiskStatus, ForvenTrade } from '$lib/api';
	import { livePrice, liveUnrealizedUsd } from '$lib/utils/livePnl';
	import { finite, formatPct, formatUsd } from '$lib/utils/liveDashboard';
	import { elapsed, shortDateTime } from '$lib/utils/forge/time';
	import { fmtPx } from '$lib/utils/tradingDesk/format';

	type BudgetPosition = NonNullable<NonNullable<ForvenRiskStatus['portfolio_budget_live']>['positions']>[number];

	export let trades: ForvenTrade[] = [];
	export let prices: Record<string, number> = {};
	export let budgetPositions: BudgetPosition[] = [];
	export let now = Date.now();

	// Preserve significant digits when a small token would round to zero.
	function price(value: number | null) {
		return value !== null && value > 0 && value < .01
			? value.toLocaleString('en-US', { maximumSignificantDigits: 6 }) : fmtPx(value);
	}

	let detailed = false;
	$: budgetById = new Map(budgetPositions.filter(item => item.trade_id).map(item => [item.trade_id, item]));
	$: rows = trades.map(trade => {
		const budget = budgetById.get(trade.id);
		const entry = finite(trade.fill_entry_price) ?? finite(trade.entry_price);
		const mark = livePrice(trade.asset, prices);
		const size = finite(trade.size);
		const stop = finite(budget?.stop_price);
		const direction = trade.direction?.trim().toLowerCase();
		const hasSide = direction === 'long' || direction === 'short';
		const stopDistance = stop !== null && mark && hasSide
			? (direction === 'short' ? stop - mark : mark - stop) / mark : null;
		const strategyId = String(trade.strategy_id ?? trade.strategy ?? '');
		return {
			id: trade.id, asset: trade.asset || '—', direction, strategyId,
			strategyName: trade.strategy_name, isBot: strategyId.startsWith('bot:'),
			entry, mark, pnl: hasSide ? liveUnrealizedUsd(trade, prices) : null,
			notional: size !== null && mark !== null ? Math.abs(size * mark) : finite(budget?.notional_usd),
			leverage: finite(trade.leverage), stop, stopDistance, stopReported: budget?.stop_price !== undefined,
			risk: finite(budget?.risk_usd), book: budget?.book ?? trade.book,
			openedAt: trade.opened_at,
		};
	});
	$: priced = rows.filter(row => row.pnl !== null);
	$: totalPnl = priced.length ? priced.reduce((sum, row) => sum + (row.pnl ?? 0), 0) : null;
	$: maxMove = priced.reduce((max, row) => Math.max(max, Math.abs(row.pnl ?? 0)), 0);
</script>

<section class="positions" data-testid="live-positions">
	<header>
		<h2>Live positions <span>({rows.length})</span></h2>
		{#if rows.length}
			<div class="total">
				Unrealized <strong class:gain={totalPnl && totalPnl > 0} class:loss={totalPnl && totalPnl < 0}>{formatUsd(totalPnl, true)}</strong>
				{#if priced.length < rows.length} · {priced.length}/{rows.length} priced{/if}
			</div>
		{/if}
		<div class="actions">
			{#if rows.length}
				<button type="button" aria-pressed={detailed} on:click={() => detailed = !detailed}>
					{detailed ? 'Fewer columns' : 'More columns'}
				</button>
			{/if}
			<a href="/live-trades">Live trades →</a>
		</div>
	</header>
	{#if !rows.length}
		<p class="empty">No open live positions.</p>
	{:else}
		<div class="scroll">
			<table aria-label="Live positions">
				<thead>
					<tr>
						<th>Position</th>
						<th>Strategy</th>
						<th>Entry</th>
						<th>Mark</th>
						<th>Unrealized</th>
						<th title="Recorded stop price and distance from the current mark">Stop</th>
						<th>Notional</th>
						{#if detailed}
							<th>Open risk</th>
							<th>Wallet</th>
						{/if}
						<th>Age</th>
					</tr>
				</thead>
				<tbody>
					{#each rows as row, i (row.id || i)}
						<tr>
							<td class="position">
								<strong>{row.asset}</strong>
								<span class="side" class:gain={row.direction === 'long'} class:loss={row.direction === 'short'}>
									{row.direction || '—'}{row.leverage ? ' · ' + row.leverage + '×' : ''}
								</span>
							</td>
							<td class="strategy">
								{#if row.isBot}
									<a href="/bot-factory" title={row.strategyId}>Bot ↗</a>
								{:else if row.strategyId}
									<a href={'/live-trades?select=' + encodeURIComponent(row.strategyId)} title={row.strategyName || 'Open in live trades'}>{row.strategyId} ↗</a>
								{:else}
									—
								{/if}
							</td>
							<td data-label="Entry">{price(row.entry)}</td>
							<td data-label="Mark"><strong>{price(row.mark)}</strong></td>
							<td class="pnl" data-label="Unrealized">
								<div class="move" class:gain={(row.pnl ?? 0) > 0} class:loss={(row.pnl ?? 0) < 0}>
									{#if row.pnl !== null && maxMove}
										<span class="track" aria-hidden="true">
											<i class:negative={row.pnl < 0} style:width={Math.abs(row.pnl) / maxMove * 50 + '%'}></i>
										</span>
									{/if}
									<strong>{formatUsd(row.pnl, true)}</strong>
								</div>
							</td>
							<td data-label="Stop">
								{#if row.stop === null}
									<span class:loss={row.stopReported}>{row.stopReported ? 'None' : 'Unknown'}</span>
								{:else}
									{price(row.stop)}
									{#if row.stopDistance !== null}
										<small class:loss={row.stopDistance <= 0}>{formatPct(row.stopDistance)} away</small>
									{/if}
								{/if}
							</td>
							<td data-label="Notional">{formatUsd(row.notional)}</td>
							{#if detailed}
								<td data-label="Open risk">{formatUsd(row.risk)}</td>
								<td data-label="Wallet">{row.book ?? '—'}</td>
							{/if}
							<td data-label="Age" title={shortDateTime(row.openedAt)}>{elapsed(row.openedAt, now)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</section>

<style>
	.positions { container: positions / inline-size; min-width: 0; background: #101824; border: 1px solid #253146; border-radius: 14px; overflow: hidden; color: #a4b5cc; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
	header, .actions, .total, .position > span, .move { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px; }
	header { padding: 15px 20px; }
	h2 { color: #edf4ff; font-weight: 600; font-size: 16px; }
	h2 span { color: #a4b5cc; font-size: 14px; font-weight: 500; }
	.total { gap: 6px; }
	.total strong { font-size: 15px; }
	.actions { margin-left: auto; }
	button { border: 1px solid #2d3b51; background: #152132; color: #c1d5ef; border-radius: 8px; padding: 6px 10px; }
	button:hover, button[aria-pressed=true] { background: #1f324c; color: #e9f1fe; }
	a { color: #8dbfff; font-weight: 500; }
	a:hover { color: #c9e3ff; text-decoration: underline; }
	.empty { padding: 6px 20px 22px; }
	.scroll { overflow: auto; max-height: 425px; }
	table { width: 100%; text-align: right; }
	thead { background: #0d1521; position: sticky; top: 0; z-index: 1; }
	th, td { padding: 10px 12px; }
	th { font-size: 12px; font-weight: 500; }
	th:nth-child(-n+2), td:nth-child(-n+2) { text-align: left; }
	th:first-child, td:first-child { padding-left: 20px; }
	th:last-child, td:last-child { padding-right: 20px; }
	td { border-top: 1px solid #223044; color: #d3e1f2; font-size: 14px; }
	tbody tr:hover { background: #142033; }
	strong { font-weight: 600; }
	.position strong { color: #edf4ff; }
	.side, small { display: block; font-size: 12px; color: #a4b5cc; }
	.side { text-transform: capitalize; }
	.gain { color: #59dabc; }
	.loss { color: #ff99a6; }
	.move { justify-content: flex-end; gap: 8px; }
	.move strong { min-width: 66px; }
	.track { width: 74px; height: 4px; background: #233145; position: relative; border-radius: 2px; }
	.track::after { content: ''; position: absolute; top: -2px; left: 50%; height: 8px; width: 1px; background: #71829b; }
	.track i { position: absolute; left: 50%; height: 100%; background: currentColor; border-radius: 2px; }
	.track i.negative { left: auto; right: 50%; }
	@container positions (max-width: 1040px) {
		.track { display: none; }
		th, td { padding-inline: 7px; }
	}
	@container positions (max-width: 815px) {
		header { padding: 14px; gap: 8px 12px; }
		.scroll { max-height: none; }
		table, tbody { display: block; }
		thead { display: none; }
		tr { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); align-items: start; gap: 10px; padding: 14px; border-top: 1px solid #253146; }
		td, td:first-child, td:last-child { text-align: left; padding: 0; border: 0; font-size: 13px; }
		.position { grid-column: span 2; }
		.position > span { display: inline-flex; margin-left: 5px; }
		td.strategy { text-align: right; }
		.move { justify-content: start; }
		td[data-label]::before { display: block; content: attr(data-label); font-size: 12px; color: #a4b5cc; }
	}
	@container positions (max-width: 480px) {
		tr { grid-template-columns: repeat(2, minmax(0, 1fr)); }
		.position { grid-column: span 1; }
		.actions { width: 100%; justify-content: space-between; }
	}
</style>
