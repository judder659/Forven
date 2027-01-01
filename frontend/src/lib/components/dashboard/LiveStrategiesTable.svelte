<script lang="ts">
	import type { ForvenRiskStatus } from '$lib/api';
	import type { LiveFleetStrategy, LiveStrategyState } from '$lib/api/dashboard';
	import { finite, formatPct, formatUsd } from '$lib/utils/liveDashboard';
	import { ago, parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';

	type Sizing = NonNullable<NonNullable<ForvenRiskStatus['portfolio_budget_live']>['strategy_sizing']>[number];

	export let strategies: LiveFleetStrategy[] = [];
	export let sizing: Sizing[] = [];
	export let liveBotsArmed = 0;
	export let now = Date.now();

	const states: Record<LiveStrategyState, { rank: number; label: string; hint: string }> = {
		exit_blocked: { rank: 0, label: 'Exit refused', hint: 'Holding a position whose exit signal was refused.' },
		stale: { rank: 1, label: 'Not scanned', hint: 'The scanner has not evaluated this strategy recently.' },
		blocked: { rank: 2, label: 'Blocked', hint: 'The latest entry signal was refused.' },
		in_position: { rank: 3, label: 'In position', hint: 'Holding a live position.' },
		watching: { rank: 4, label: 'Watching', hint: 'Flat and being scanned for entry signals.' },
	};

	let query = '';
	let state: LiveStrategyState | '' = '';
	let sort = 'state';
	let list: HTMLDivElement;

	function market(row: LiveFleetStrategy): string {
		return [row.symbol, row.timeframe].filter(Boolean).join(' · ') || '—';
	}

	function scanSummary(scan: NonNullable<LiveFleetStrategy['last_scan']>): string {
		if (scan.signal_type === 'evaluate') return 'No signal';
		if (scan.executed) return scan.signal_type + ' filled';
		if (!scan.reason || scan.reason === 'evaluation_only') return scan.signal_type + ' signal';
		if (scan.reason === 'no_actionable_position_or_order') return scan.signal_type + ' · nothing to do';
		return scan.signal_type + ' blocked';
	}

	function net(row: LiveFleetStrategy) {
		return row.trades.closed ? measuredNet(row.trades) : null;
	}

	// Incomplete results must never sort as a zero profit.
	function compare(a: LiveFleetStrategy, b: LiveFleetStrategy, key: string) {
		if (key === 'highest' || key === 'lowest') {
			const left = net(a);
			const right = net(b);
			if (left === null || right === null) return Number(left === null) - Number(right === null);
			return key === 'highest' ? right - left : left - right;
		}
		if (key === 'activity') return (parseUtc(b.trades.last_trade_at) ?? 0) - (parseUtc(a.trades.last_trade_at) ?? 0);
		if (key === 'market') return market(a).localeCompare(market(b));
		return states[a.state].rank - states[b.state].rank;
	}

	$: sizingById = new Map(sizing.map(entry => [entry.strategy_id, entry]));
	$: term = query.trim().toLowerCase();
	$: matches = strategies.filter(row => !term || [row.strategy_id, row.display_name, row.name, market(row)]
		.some(field => field?.toLowerCase().includes(term)));
	$: filtered = matches.filter(row => !state || row.state === state)
		.sort((a, b) => compare(a, b, sort) || a.strategy_id.localeCompare(b.strategy_id));
	$: if (list) resetScroll(list, term, state, sort);

	// Keep the operator's scroll position on background refreshes.
	function resetScroll(element: HTMLDivElement, _term: string, _state: string, _sort: string) {
		element.scrollTop = 0;
	}
</script>

<section class="strategies" data-testid="live-strategies">
	<header>
		<h2>Live strategies <span>({strategies.length})</span></h2>
		{#if liveBotsArmed > 0}
			<a href="/bot-factory">+ {liveBotsArmed} live {liveBotsArmed === 1 ? 'bot' : 'bots'} →</a>
		{/if}
		{#if strategies.length}
			<div class="controls">
				<input type="search" aria-label="Search live strategies" placeholder="Name, ID or market" bind:value={query} />
				<select aria-label="Filter live strategies by state" bind:value={state}>
					<option value="">All states</option>
					{#each Object.entries(states) as [value, chip]}
						<option {value}>{chip.label} ({matches.filter(row => row.state === value).length})</option>
					{/each}
				</select>
				<select aria-label="Sort live strategies" bind:value={sort}>
					<option value="state">By state</option>
					<option value="highest">Highest net P&amp;L</option>
					<option value="lowest">Lowest net P&amp;L</option>
					<option value="activity">Latest trade</option>
					<option value="market">By market</option>
				</select>
			</div>
		{/if}
	</header>
	{#if state || term}
		<div class="filters" role="status">
			{filtered.length} of {strategies.length}
			<button type="button" on:click={() => { query = ''; state = ''; }}>Clear filters</button>
		</div>
	{/if}
	{#if !strategies.length}
		<p class="empty">No strategies are at the live stage.</p>
	{:else if !filtered.length}
		<p class="empty">No live strategies match these filters.</p>
	{:else}
		<div class="scroll" bind:this={list}>
			<table aria-label="Live strategies">
				<thead>
					<tr>
						<th>Strategy</th>
						<th>State</th>
						<th class="number" title="Effective live sizing per trade">Size</th>
						<th class="number">Closed trades</th>
						<th class="number" title="Realized, net of recorded fees and funding">Net P&amp;L</th>
						<th>Last trade</th>
						<th>Last scan</th>
						<th>Blocked entries</th>
					</tr>
				</thead>
				{#each filtered as row (row.strategy_id)}
					{@const chip = states[row.state]}
					{@const size = sizingById.get(row.strategy_id)}
					{@const blocked = row.blocked_entries}
					{@const reason = row.state === 'exit_blocked' ? row.blocked_exits?.last_positioned_reason || row.last_scan?.reason
						: row.state === 'blocked' ? blocked.in_force_reason || blocked.last_reason : null}
					{@const trades = row.trades}
					{@const pnl = net(row)}
					{@const coverage = coverageNote(trades)}
					<tbody>
						<tr>
							<td class="identity">
								<a class="name" href={'/lab/strategy/' + encodeURIComponent(row.strategy_id)}>
									{row.display_name || row.name || row.strategy_id}
								</a>
								<div class="byline">
									{market(row)} ·
									<a href={'/live-trades?select=' + encodeURIComponent(row.strategy_id)} title="Open in live trades">{row.strategy_id} ↗</a>
								</div>
							</td>
							<td class="state"><span data-state={row.state} title={chip.hint}>{chip.label}</span></td>
							<td class="number" data-label="Size" title={size ? size.binding === 'manual' ? 'Manual cap' : 'Equal share of the account' : ''}>
								{formatUsd(finite(size?.effective_usd))}
							</td>
							<td class="number" data-label="Closed trades">
								{trades.closed}
								<small>{trades.wins}W · {trades.losses}L</small>
								{#if trades.failed > 0}
									<small class="loss" title="Orders that failed at the exchange">{trades.failed} failed</small>
								{/if}
							</td>
							<td class="number" data-label="Net P&L">
								<strong class:gain={(pnl ?? 0) > 0} class:loss={(pnl ?? 0) < 0}>{formatUsd(pnl, true)}</strong>
								{#if coverage}<small>{coverage}</small>{/if}
								{#if trades.win_rate != null}<small>{formatPct(trades.win_rate, 0)} wins</small>{/if}
							</td>
							<td data-label="Last trade" title={shortDateTime(trades.last_trade_at)}>
								{trades.last_trade_at ? ago(trades.last_trade_at, now) : 'Never'}
							</td>
							<td data-label="Last scan">
								{#if row.last_scan}
									<time title={shortDateTime(row.last_scan.at)}>{ago(row.last_scan.at, now)}</time>
									<small>{scanSummary(row.last_scan)}</small>
								{:else}
									Never
								{/if}
							</td>
							<td data-label="Blocked entries" title={blocked.top_reason || ''}>
								{#if blocked.count > 0}
									{blocked.count}× in {blocked.window_days}d
									<small>Last {ago(blocked.last_at, now)}</small>
								{:else}
									<small>None in {blocked.window_days}d</small>
								{/if}
							</td>
						</tr>
						{#if reason}
							<tr class="explanation">
								<td colspan="8">
									<details>
										<summary>{row.state === 'exit_blocked' ? 'Why the exit was refused' : 'Why the entry was blocked'}</summary>
										<p>{reason}</p>
									</details>
								</td>
							</tr>
						{/if}
					</tbody>
				{/each}
			</table>
		</div>
	{/if}
</section>

<style>
	.strategies { container: strategies / inline-size; min-width: 0; border: 1px solid #253146; border-radius: 14px; overflow: hidden; background: #101824; color: #a4b5cc; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
	header, .controls, .filters { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 14px; }
	header { padding: 15px 20px; }
	h2 { color: #edf4ff; font-weight: 600; font-size: 16px; }
	h2 span { color: #a4b5cc; font-size: 14px; font-weight: 500; }
	a, button, summary { color: #8dbfff; cursor: pointer; }
	a:hover, button:hover, summary:hover { color: #c9e3ff; text-decoration: underline; }
	.controls { margin-left: auto; gap: 8px; }
	input, select { color: #dce8fa; font-size: 13px; background: #0c1420; padding: 7px 10px; border: 1px solid #2b3b53; border-radius: 8px; min-height: 35px; min-width: 0; }
	input { width: 210px; }
	select { cursor: pointer; }
	.filters { padding: 0 20px 12px; }
	.empty { padding: 6px 20px 22px; }
	.scroll { overflow: auto; max-height: 550px; }
	table { width: 100%; text-align: left; }
	thead { position: sticky; top: 0; background: #0d1521; z-index: 1; }
	th { font-weight: 500; font-size: 12px; }
	th, td { padding: 10px; }
	th:first-child, td:first-child { padding-left: 20px; }
	th:last-child, td:last-child { padding-right: 20px; }
	tbody { border-top: 1px solid #223044; }
	tbody:hover { background: #142033; }
	td { color: #d3e1f2; }
	.number { text-align: right; font-size: 14px; }
	th.number { font-size: 12px; }
	.identity { width: 27%; }
	.name { color: #edf4ff; font-size: 14px; font-weight: 500; }
	.name:hover { color: #8dbfff; }
	.byline, small { display: block; color: #a4b5cc; font-size: 12px; margin-top: 2px; }
	.state span { white-space: nowrap; display: inline-flex; align-items: center; gap: 6px; color: #a4b5cc; font-weight: 500; }
	.state span::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
	.state [data-state=blocked] { color: #f4c47e; }
	.state [data-state=in_position], .gain { color: #59dabc; }
	.state [data-state=exit_blocked], .state [data-state=stale], .loss { color: #ff99a6; }
	.explanation td { padding-top: 0; font-size: 12px; }
	.explanation p { max-width: 95ch; margin-top: 5px; white-space: pre-wrap; }
	@container strategies (max-width: 930px) {
		header { padding: 14px; }
		.controls { width: 100%; }
		input { flex: 2 1 180px; }
		select { flex: 1 1 120px; }
		.filters { padding-inline: 14px; }
		table, tbody { display: block; }
		thead { display: none; }
		tr { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); align-items: start; padding: 14px; gap: 10px; }
		td, td:first-child, td:last-child, .number { font-size: 13px; padding: 0; text-align: left; }
		.identity { grid-column: span 2; width: auto; }
		td.state { text-align: right; }
		td[data-label]::before { display: block; content: attr(data-label); font-size: 12px; color: #a4b5cc; }
		.explanation { display: block; padding-top: 0; }
	}
	@container strategies (max-width: 480px) {
		.scroll { max-height: none; }
		tr { grid-template-columns: repeat(2, minmax(0,1fr)); }
		.identity { grid-column: 1 / -1; }
		td.state { grid-column: 1 / -1; text-align: left; }
		select { font-size: 12px; padding: 6px; }
	}
</style>
