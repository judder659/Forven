<script lang="ts">
	import type { ProprScorecard } from '$lib/api/propr';
	import { fmtPrice, fmtR, fmtWhen, signedUsd, toneOf, measured } from './format';
	export let scorecard: ProprScorecard;
	let filter = '';
	let rows = 25;
	let trades = 12;
	let onRoster = false;
	let order = 'risk';
	const healthClass: Record<string, string> = {
		ok: 'border-emerald-500/40 text-emerald-400',
		info: 'border-sc-line2 text-sc-ink3',
		warn: 'border-amber-500/40 text-amber-400',
		bad: 'border-red-500/40 text-red-400',
	};
	const healthRank: Record<string, number> = { bad: 0, warn: 1, info: 2, ok: 3 };
	$: scoreRows = scorecard.strategies.filter(r => (!onRoster || r.on_roster)
		&& [r.strategy_id, r.name, r.stage, r.timeframe, r.health.label].join(' ').toLowerCase().includes(filter.trim().toLowerCase())
	).sort((a, b) => {
		if (order === 'result') return Number(b.mirror.closed > 0) - Number(a.mirror.closed > 0) || b.mirror.pnl_usd - a.mirror.pnl_usd;
		if (order === 'activity') return b.mirror.closed - a.mirror.closed;
		if (order === 'missed') return b.forward.missed - a.forward.missed;
		return Number(b.on_roster) - Number(a.on_roster) ||
			(healthRank[a.health.level] ?? 9) - (healthRank[b.health.level] ?? 9) || a.strategy_id.localeCompare(b.strategy_id);
	});
	$: scoreTrades = [...scorecard.trades].reverse();
	$: visibleTrades = scoreTrades.slice(0, trades);
	$: closed = scoreTrades.filter(t => !t.venue_open && !t.result_pending && measured(t.pnl_usd));
	$: pendingResults = scoreTrades.filter(t => t.result_pending).length;
	$: measuredR = closed.map(t => t.r).filter(measured);
	$: totalR = measuredR.length ? measuredR.reduce((sum, value) => sum + value, 0) : null;
	$: winRate = closed.length ? (closed.filter(t => measured(t.pnl_usd) && t.pnl_usd > 0).length / closed.length * 100).toFixed(1) + '%' : '—';
	$: account = scorecard.account;
</script>

<!-- ─────────────────────── scorecard ─────────────────────── -->
<div class="terminal-card min-w-0 p-3 sm:p-4 space-y-3">
	<div class="flex flex-wrap items-baseline justify-between gap-2">
		<div>
			<h2 class="text-[14px] font-semibold text-sc-ink">Performance by strategy</h2>
			<p class="text-[11px] text-sc-ink3">
				Compare source trades since each strategy joined with locally recorded Propr fills.
				1R is the amount at risk at the original stop.
			</p>
		</div>
		{#if scorecard?.ledger_refreshed_at}
			<span class="text-[11px] text-sc-ink3">Venue fills · {fmtWhen(scorecard.ledger_refreshed_at)}</span>
		{/if}
	</div>
	{#if measured(account?.trading_net_usd) || scorecard.fidelity?.trades}
		<div class="flex flex-wrap gap-x-5 gap-y-2 rounded-md bg-sc-panel2 px-3 py-2 text-xs text-sc-ink2">
			{#if measured(account?.trading_net_usd)}
				<span>Trading after fees <strong class={toneOf(account.trading_net_usd)}>{signedUsd(account.trading_net_usd)}</strong></span>
			{/if}
			{#if measured(account?.other_usd)}
				<span title="Account change less trading results">Other changes <strong class={toneOf(account.other_usd)}>{signedUsd(account.other_usd)}</strong></span>
			{/if}
			{#if account?.unattributed?.positions || account?.unattributed?.realized_usd || account?.unattributed?.fees_usd}
				<span>Unmatched venue fills · {signedUsd(account.unattributed.realized_usd - account.unattributed.fees_usd)} after fees</span>
			{/if}
			{#if scorecard.fidelity?.trades}
				<span>Matched fills · Propr {fmtR(scorecard.fidelity.mirror_sum_r, 3)} / source {fmtR(scorecard.fidelity.source_sum_r, 3)} over {scorecard.fidelity.trades} {scorecard.fidelity.trades === 1 ? 'trade' : 'trades'}</span>
			{/if}
		</div>
	{/if}
	{#if scorecard.strategies.length}
		<div class="flex flex-wrap items-center gap-2 text-xs text-sc-ink2">
			<input type="search" class="terminal-input min-w-0 flex-1 basis-44 sm:max-w-xs" placeholder="Find a strategy or status" aria-label="Search strategy performance" bind:value={filter} on:input={() => rows = 25} />
			<select bind:value={order} aria-label="Sort performance" class="terminal-select max-w-full sm:w-auto">
				<option value="risk">Needs attention first</option>
				<option value="result">Highest Propr P&amp;L</option>
				<option value="activity">Most closed trades</option>
				<option value="missed">Most missed trades</option>
			</select>
			<label class="flex items-center gap-1.5"><input type="checkbox" bind:checked={onRoster} />On roster</label>
			<span class="ml-auto tabular-nums text-sc-ink3">{Math.min(rows, scoreRows.length)} of {scoreRows.length}</span>
		</div>
	{/if}
	{#if !scorecard.strategies.length}
		<div class="rounded-md border border-dashed border-sc-line2 p-5 text-center text-[13px] text-sc-ink2">No mirrored results yet. Review your strategy selection under Strategy mirror.</div>
	{:else if !scoreRows.length}
		<button class="terminal-button" on:click={() => { filter = ''; onRoster = false; }}>No matches · Clear filters</button>
	{:else}
		<div class="performance-table min-w-0 overflow-x-auto rounded-md border border-sc-line">
			<table class="w-full min-w-[850px] text-[12px] tabular-nums">
				<thead>
					<tr class="border-b border-sc-line text-left font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
						<th class="py-1.5 pr-3">Strategy</th>
						<th class="py-1.5 pr-3">Status</th>
						<th class="py-1.5 pr-3 text-right">Source trades</th>
						<th class="py-1.5 pr-3 text-right">Source result</th>
						<th class="py-1.5 pr-3 text-right">Propr closes</th>
						<th class="py-1.5 pr-3 text-right">Propr P&L</th>
						<th class="py-1.5 pr-3 text-right">Missed</th>
						<th class="py-1.5 text-right" title="Average entry price gap vs the source trade; positive is worse">Slippage</th>
					</tr>
				</thead>
				<tbody>
					{#each scoreRows.slice(0, rows) as row (row.strategy_id)}
						{@const reasons = Object.entries(row.forward.missed_reasons)
							.map(([why, n]) => `${n}× ${why}`)
							.join('\n')}
						<tr class={`border-b border-sc-line ${row.on_roster ? '' : 'opacity-60'}`}>
							<td data-label="Strategy" class="py-1.5 pr-3">
								<a href={'/lab/strategy/' + encodeURIComponent(row.strategy_id)} class="block max-w-[220px] truncate font-semibold text-sc-accent hover:underline" title={row.name || row.strategy_id}>{row.name || row.strategy_id}</a>
								<div class="max-w-[220px] truncate text-[11px] text-sc-ink3" title={row.name ?? ''}>
									{row.strategy_id} · {row.on_roster ? '' : 'left roster · '}{row.stage ?? 'missing'}{row.timeframe ? ` · ${row.timeframe}` : ''}
								</div>
							</td>
							<td data-label="Status" class="py-1.5 pr-3">
								<details>
								<summary class={'cursor-pointer whitespace-nowrap rounded border px-1.5 py-1 text-xs ' + (healthClass[row.health.level] ?? '')}>{row.health.label}</summary>
								<p class="mt-1 w-44 max-w-full whitespace-normal text-xs text-sc-ink2">{row.health.detail}</p>
							</details>
							</td>
							<td data-label="Source trades" class="py-1.5 pr-3 text-right text-sc-ink2">
								{row.forward.trades}
								{#if row.forward.with_r}<span class="text-sc-ink3">· {row.forward.wins} won</span>{/if}
								<div class="text-[11px] text-sc-ink3">{row.joined_at ? 'Since ' + fmtWhen(row.joined_at).split(',')[0] : 'Recorded history'}</div>
							</td>
							<td data-label="Source result" class={`py-1.5 pr-3 text-right ${toneOf(row.forward.sum_r)}`}>
								{fmtR(row.forward.sum_r, 1)}
								{#if row.forward.mean_r !== null}
									<div class="text-[11px] text-sc-ink3">{fmtR(row.forward.mean_r)} avg</div>
								{/if}
							</td>
							<td data-label="Propr closes" class="py-1.5 pr-3 text-right text-sc-ink2">
								{row.mirror.closed}
								{#if row.mirror.closed}<span class="text-sc-ink3">· {row.mirror.wins} won</span>{/if}
								{#if row.mirror.pending}<div class="text-amber-400">{row.mirror.pending} awaiting fills</div>{/if}
							</td>
							<td data-label="Propr P&L" class={`py-1.5 pr-3 text-right ${toneOf(row.mirror.pnl_usd)}`}>
								{row.mirror.closed ? signedUsd(row.mirror.pnl_usd) : '—'}
								{#if row.mirror.sum_r !== null}
									<div class="text-[11px] text-sc-ink3">{fmtR(row.mirror.sum_r, 1)}</div>
								{/if}
							</td>
							<td data-label="Missed" class="py-1.5 pr-3 text-right">
								{#if row.forward.missed}
									<details class="text-amber-400">
									<summary class="cursor-pointer" aria-label={'Why ' + row.forward.missed + ' trades were missed'}>{row.forward.missed}</summary>
									<p class="mt-1 w-40 max-w-full whitespace-pre-line text-left text-xs text-sc-ink2">{reasons}</p>
								</details>
								{:else}
									<span class="text-sc-ink3">0</span>
								{/if}
							</td>
							<td data-label="Slippage" class="py-1.5 text-right text-sc-ink3">
								{row.mirror.avg_entry_slippage_bps === null ? '—' : `${row.mirror.avg_entry_slippage_bps.toFixed(1)} bps`}
							</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
		<div class="flex flex-wrap items-center justify-between gap-2 text-xs text-sc-ink3">
			<span>Open a status or missed count for details. Source results use trades with measured risk.</span>
			{#if scoreRows.length > rows}
				<button class="terminal-button" on:click={() => rows += 25}>Show more strategies</button>
			{/if}
		</div>
	{/if}
</div>

<!-- ─────────────────────── mirrored trade history ─────────────────────── -->
{#if scoreTrades.length > 0}
	<div class="terminal-card min-w-0 p-3 sm:p-4 space-y-2">
		<div class="flex flex-wrap items-baseline justify-between gap-2">
			<h2 class="text-[14px] font-semibold text-sc-ink">Mirrored trades</h2>
			<span class="text-[11px] text-sc-ink3">{fmtWhen(scoreTrades[scoreTrades.length - 1].opened_at)} – {fmtWhen(scoreTrades[0].opened_at)}</span>
		</div>
		<div class="flex flex-wrap gap-3 text-xs text-sc-ink2">
			<span>{closed.length} verified {closed.length === 1 ? 'close' : 'closes'}{closed.length ? ' · ' + winRate + ' won' : ''}</span>
			{#if pendingResults}<span class="text-amber-400">{pendingResults} awaiting closing fills or fees</span>{/if}
			<span class={toneOf(totalR)}>{fmtR(totalR)} across {measuredR.length} measured {measuredR.length === 1 ? 'close' : 'closes'}</span>
			<span class="text-sc-ink3">Latest {scoreTrades.length} mirrored {scoreTrades.length === 1 ? 'trade' : 'trades'}, up to 200</span>
		</div>
		<div class="performance-table min-w-0 overflow-x-auto rounded-md border border-sc-line">
			<table class="w-full min-w-[740px] text-xs tabular-nums">
				<thead>
					<tr class="border-b border-sc-line text-left font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
						<th class="py-1 pr-2">Opened</th>
						<th class="py-1 pr-2">Strategy</th>
						<th class="py-1 pr-2">Trade</th>
						<th class="py-1 pr-2 text-right">Entry → exit</th>
						<th class="py-1 pr-2 text-right">P&L</th>
						<th class="py-1 pr-2 text-right">Propr R</th>
						<th class="py-1 text-right">Source R</th>
					</tr>
				</thead>
				<tbody>
					{#each visibleTrades as t (t.order_id ?? t.trade_id)}
						<tr class="border-b border-sc-line text-sc-ink2">
							<td data-label="Opened" class="py-1 pr-2 text-sc-ink3">{fmtWhen(t.opened_at)}</td>
							<td data-label="Strategy" class="py-1 pr-2">{t.strategy_id} <span class="text-sc-ink3">({t.execution_type})</span></td>
							<td data-label="Trade" class="py-1 pr-2">
								<span class="font-semibold">{t.asset}</span>
								<span class={t.direction === 'short' ? 'text-red-400' : 'text-emerald-400'}>{t.direction}</span>
								{#if t.shared_position}
									<span class="text-sc-ink3" title="Shared a netted venue position with another mirrored trade; P&L split by quantity">· shared</span>
								{/if}
							</td>
							<td data-label="Entry → exit" class="py-1 pr-2 text-right">
								{fmtPrice(t.entry_fill)} → {t.venue_open ? 'open' : t.result_pending ? 'unverified' : fmtPrice(t.exit_fill)}
							</td>
							<td data-label="P&L" class={`py-1 pr-2 text-right ${t.venue_open ? 'text-sc-ink3' : toneOf(t.pnl_usd)}`}>
								{t.venue_open ? '—' : signedUsd(t.pnl_usd)}
							</td>
							<td data-label="Propr R" class={`py-1 pr-2 text-right ${toneOf(t.r)}`}>{fmtR(t.r)}</td>
							<td data-label="Source R" class={`py-1 text-right ${toneOf(t.source_r)}`}>{fmtR(t.source_r)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
		{#if scoreTrades.length > trades}
			<button class="terminal-button" on:click={() => trades += 25}>Show more fills</button>
		{/if}
	</div>
{/if}

<style lang="postcss">
	thead { @apply bg-sc-panel2; }
	td:first-child, th:first-child { @apply pl-3; }
	td:last-child, th:last-child { @apply pr-3; }
	td { @apply py-2; }
	tr:last-child { border-bottom: none; }
	.performance-table { container-type: inline-size; }
	@container (max-width: 55rem) {
		table, tbody { display: block; min-width: 0; }
		thead { position: absolute; clip-path: inset(50%); width: 1px; height: 1px; overflow: hidden; }
		tbody tr {
			display: grid;
			grid-template-columns: repeat(2, minmax(0, 1fr));
			gap: 0.75rem;
			padding: 0.9rem;
		}
		tbody tr td:nth-child(n) { min-width: 0; padding: 0; text-align: left; }
		td[data-label]::before {
			display: block;
			content: attr(data-label);
			color: var(--text-secondary);
			font-size: 0.6875rem;
			margin-bottom: 0.125rem;
		}
		td summary { white-space: normal; }
		td a { max-width: 100%; }
	}
</style>
