<script lang="ts">
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	/**
	 * One row per live strategy: is it holding, watching, blocked or not being
	 * scanned, what it has made net of costs, and why its entries were refused.
	 */
	import type { ForvenRiskStatus } from '$lib/api';
	import type { LiveFleetStrategy, LiveStrategyState } from '$lib/api/dashboard';
	import { finite, formatAge, formatPct, formatUsd, pnlTone } from '$lib/utils/liveDashboard';

	type Sizing = NonNullable<NonNullable<ForvenRiskStatus['portfolio_budget_live']>['strategy_sizing']>[number];

	export let strategies: LiveFleetStrategy[] = [];
	export let sizing: Sizing[] = [];
	export let liveBotsArmed = 0;
	export let now = Date.now();

	const STATE_ORDER: Record<LiveStrategyState, number> = { stale: 0, exit_blocked: 1, blocked: 2, in_position: 3, watching: 4 };
	const STATE_CHIP: Record<LiveStrategyState, { label: string; tone: string; hint: string }> = {
		exit_blocked: {
			label: 'Exit refused',
			tone: 'border-red-800 bg-red-500/10 text-red-300',
			hint: 'Holding a live position whose exit signal was refused.',
		},
		in_position: {
			label: 'In position',
			tone: 'border-emerald-900 bg-emerald-500/10 text-emerald-400',
			hint: 'Holding a live position.',
		},
		watching: {
			label: 'Watching',
			tone: 'border-sc-line2 text-sc-ink2',
			hint: 'Flat and being scanned; waiting for an entry signal.',
		},
		blocked: {
			label: 'Blocked',
			tone: 'border-amber-800 bg-amber-500/10 text-amber-300',
			hint: 'Its latest entry signal was refused by the live path.',
		},
		stale: {
			label: 'Not scanned',
			tone: 'border-red-800 bg-red-500/10 text-red-300',
			hint: 'The scanner has not evaluated it recently.',
		},
	};

	$: sizingById = new Map(sizing.map((entry) => [entry.strategy_id, entry]));
	$: rows = [...strategies].sort(
		(a, b) => STATE_ORDER[a.state] - STATE_ORDER[b.state] || a.strategy_id.localeCompare(b.strategy_id),
	);

	let query = '';
	let state: LiveStrategyState | '' = '';
	$: term = query.trim().toLowerCase();
	$: filtered = rows.filter(row => (!state || row.state === state) &&
		(!term || [row.strategy_id, row.display_name, row.name, market(row)]
			.some(field => field?.toLowerCase().includes(term))));

	function scanSummary(scan: LiveFleetStrategy['last_scan']): string {
		if (!scan) return 'never scanned';
		if (scan.signal_type === 'evaluate') return 'no signal';
		if (scan.executed) return `${scan.signal_type} filled`;
		const reason = scan.reason ?? '';
		if (!reason || reason === 'evaluation_only') return `${scan.signal_type} signal`;
		if (reason === 'no_actionable_position_or_order') return `${scan.signal_type} · nothing to do`;
		return `${scan.signal_type} blocked`;
	}

	function market(strategy: LiveFleetStrategy): string {
		return [strategy.symbol, strategy.timeframe].filter(Boolean).join(' · ') || '—';
	}
</script>

<div class="rounded-md border border-sc-line bg-sc-panel" data-testid="live-strategies">
	<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line px-3 py-2">
		<h2 class="text-[15px] font-semibold text-sc-ink">
			Live strategies <span class="text-sc-ink3">({strategies.length})</span>
		</h2>
		{#if rows.length > 0}
			<div class="flex flex-wrap items-center gap-2">
				<input type="search" class="terminal-input sm:w-52" aria-label="Search live strategies" placeholder="Name, ID or market" bind:value={query} />
				<select class="terminal-select w-auto" aria-label="Filter live strategies by state" bind:value={state}>
					<option value="">All states</option>
					{#each Object.entries(STATE_CHIP) as [value, chip]}
						<option {value}>{chip.label}</option>
					{/each}
				</select>
				{#if state || term}
					<span class="text-xs text-sc-ink2" role="status">{filtered.length} of {rows.length}</span>
					<button class="text-sc-accent hover:underline" on:click={() => { query = ''; state = ''; }}>Clear filters</button>
				{/if}
			</div>
		{/if}
		{#if liveBotsArmed > 0}
			<a href="/bot-factory" class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 hover:text-sc-ink">
				+ {liveBotsArmed} live {liveBotsArmed === 1 ? 'bot' : 'bots'} →
			</a>
		{/if}
	</div>
	{#if rows.length === 0}
		<div class="px-3 py-4 text-xs text-sc-ink3">No strategies are at the live stage.</div>
	{:else if !filtered.length}
		<p class="px-3 py-5 text-sm text-sc-ink2">No live strategies match these filters.</p>
	{:else}
		<div class="max-h-[420px] overflow-auto">
			<table class="w-full text-left text-xs tabular-nums">
				<thead class="sticky top-0 bg-sc-panel2">
					<tr class="border-b border-sc-line font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
						<th class="px-3 py-1.5 font-medium">Strategy</th>
						<th class="px-3 py-1.5 font-medium">State</th>
						<th class="px-3 py-1.5 text-right font-medium" title="What the live sizing will put on per trade">Size</th>
						<th class="px-3 py-1.5 text-right font-medium" title="Closed live trades · wins/losses · failed orders">Trades</th>
						<th class="px-3 py-1.5 text-right font-medium" title="Realized, net of fees and funding">Net P&amp;L</th>
						<th class="px-3 py-1.5 font-medium">Last trade</th>
						<th class="px-3 py-1.5 font-medium">Last scan</th>
						<th class="px-3 py-1.5 font-medium">Blocked entries</th>
					</tr>
				</thead>
				<tbody>
					{#each filtered as strategy (strategy.strategy_id)}
						{@const chip = STATE_CHIP[strategy.state]}
						{@const size = sizingById.get(strategy.strategy_id)}
						{@const blocked = strategy.blocked_entries}
						{@const trades = strategy.trades}
						<tr class="border-t border-sc-line hover:bg-sc-panel2">
							<td class="max-w-[260px] px-3 py-1.5">
								<a href={`/lab/strategy/${encodeURIComponent(strategy.strategy_id)}`} class="font-bold text-sc-ink hover:text-sc-ink">
									{strategy.strategy_id}
								</a>
								<span class="ml-1 text-sc-ink3">{market(strategy)}</span>
								<div class="truncate text-[10px] text-sc-ink3" title={strategy.display_name || strategy.name}>
									{strategy.display_name || strategy.name}
								</div>
							</td>
							<td class="px-3 py-1.5">
								<span class="whitespace-nowrap border px-1.5 py-0.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] {chip.tone}" title={chip.hint}>
									{chip.label}
								</span>
							</td>
							<td class="px-3 py-1.5 text-right font-mono text-sc-ink2" title={size ? `${size.binding === 'manual' ? 'Manual cap' : 'Equal share of the account'}` : ''}>
								{formatUsd(finite(size?.effective_usd))}
							</td>
							<td class="px-3 py-1.5 text-right font-mono whitespace-nowrap text-sc-ink2">
								{trades.closed}
								<span class="text-sc-ink3">· {trades.wins}/{trades.losses}</span>
								{#if trades.failed > 0}
									<span class="text-red-400" title="Orders that failed at the exchange">· {trades.failed} failed</span>
								{/if}
							</td>
							<td class="px-3 py-1.5 text-right font-mono font-bold {pnlTone(trades.closed ? measuredNet(trades) : null)}">
								{trades.closed ? formatUsd(measuredNet(trades), true) : '—'}
								{#if coverageNote(trades)}
									<div class="text-[10px] font-normal text-amber-300">{coverageNote(trades)}</div>
								{/if}
								{#if trades.win_rate !== null}
									<div class="text-[10px] font-normal text-sc-ink3">win {formatPct(trades.win_rate, 0)}</div>
								{/if}
							</td>
							<td class="px-3 py-1.5 whitespace-nowrap text-sc-ink2">
								{trades.last_trade_at ? `${formatAge(trades.last_trade_at, now)} ago` : 'never'}
							</td>
							<td class="px-3 py-1.5 whitespace-nowrap text-sc-ink2">
								{#if strategy.last_scan}
									{formatAge(strategy.last_scan.at, now)} ago
									<div class="text-[10px] text-sc-ink3">{scanSummary(strategy.last_scan)}</div>
								{:else}
									never
								{/if}
							</td>
							<td class="px-3 py-1.5 text-sc-ink2">
								{#if blocked.count === 0}
									<span class="text-sc-ink3">none in {blocked.window_days}d</span>
								{:else}
									<span class={strategy.state === 'blocked' ? 'text-amber-300' : 'text-sc-ink2'} title={blocked.top_reason ?? ''}>
										{blocked.count}× in {blocked.window_days}d · last {formatAge(blocked.last_at, now)} ago
									</span>
								{/if}
							</td>
						</tr>
						{#if strategy.state === 'blocked' && blocked.last_reason}
							<tr>
								<td colspan="8" class="px-3 pb-2 pt-0 text-[11px] text-amber-300/90">
									↳ {blocked.last_reason}
								</td>
							</tr>
						{/if}
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</div>
