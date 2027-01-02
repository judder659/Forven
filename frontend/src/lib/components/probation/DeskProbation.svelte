<script lang="ts">
	/**
	 * The live desk's probation strip: every strategy trading live at reduced
	 * size (loud, striped) and the paper strategies ready to start probation.
	 * Start, size and demote live on each strategy's page; this links there.
	 */
	import type { ProbationOverview } from '$lib/api/probation';
	import ProbationBadge from './ProbationBadge.svelte';

	export let overview: ProbationOverview | null = null;
	export let historical = false;

	let showReady = false;
	let showAll = false;
	const COMPACT_LIMIT = 6;

	$: rows = overview?.strategies ?? [];
	$: readyAll = overview?.ready?.strategies ?? [];
	$: ready = readyAll.filter((r) => r.eligible);
	$: graduateAt = overview?.ladder.graduate_trades ?? 10;
	$: auto = overview?.automation;

	const href = (id: string) => `/lab/strategy/${encodeURIComponent(id)}`;

	const VERDICT_RANK: Record<string, number> = { failed: 0, ready: 1, step: 2, unmeasured: 4 };
	function rowPriority(row: ProbationOverview['strategies'][number]): number {
		if (row.verdict && row.verdict in VERDICT_RANK) return VERDICT_RANK[row.verdict];
		return row.live_trades > 0 ? 3 : 5;
	}

	$: sortedRows = [...rows].sort((a, b) => rowPriority(a) - rowPriority(b) || b.live_trades - a.live_trades);
	$: readyCount = rows.filter((r) => r.verdict === 'ready').length;
	$: failedCount = rows.filter((r) => r.verdict === 'failed').length;
	$: unmeasuredCount = rows.filter((r) => r.verdict === 'unmeasured').length;
	$: actionableRows = sortedRows.filter((r) => r.verdict === 'failed' || r.verdict === 'ready' || r.verdict === 'step');
	$: collapsible = rows.length > COMPACT_LIMIT;
	$: visibleRows = !collapsible || showAll
		? sortedRows
		: (actionableRows.length ? actionableRows : sortedRows.slice(0, 5));
	$: hiddenRowsCount = rows.length - visibleRows.length;

	function rowTone(verdict: string | null | undefined): string {
		if (verdict === 'ready') return 'border border-emerald-500/70 bg-emerald-500/20 hover:bg-emerald-500/30';
		if (verdict === 'failed') return 'border border-red-500/70 bg-red-500/20 hover:bg-red-500/30';
		if (verdict === 'unmeasured') return 'border border-amber-500/40 hover:bg-amber-400/10';
		return 'border border-transparent hover:bg-amber-400/10';
	}
</script>

{#if overview && (rows.length || ready.length)}
	<section class="grid gap-2" data-testid="desk-probation">
		{#if rows.length}
			<div class="grid gap-1.5 rounded-lg border-2 border-amber-400/70 bg-[repeating-linear-gradient(135deg,rgba(251,191,36,0.10)_0_14px,rgba(251,191,36,0.03)_14px_28px)] px-3 py-2">
				<div class="flex flex-wrap items-center gap-2 text-[12px]">
					<ProbationBadge sizePct={null} />
					{#if historical}
						<span class="font-semibold text-amber-100">Previous engine · Recorded sizes and results</span>
					{:else}
					<span class="font-semibold text-amber-100">{rows.length} live strateg{rows.length === 1 ? 'y' : 'ies'} on probation (real money, reduced size)</span>
					<span class="text-sc-ink3">{#if overview.max_strategies}· {rows.length} of {overview.max_strategies} allowed on probation {:else}· no probation cap {/if}· demotion {auto?.auto_demote ? 'automatic' : 'by hand'}</span>
					{/if}
					{#if readyCount && !historical}<span class="rounded border border-emerald-500/70 bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-200">{readyCount} READY FOR FULL SIZE</span>{/if}
					{#if failedCount}<span class="rounded border border-red-500/70 bg-red-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-red-200">{failedCount} FAILED</span>{/if}
					{#if unmeasuredCount}<span class="rounded border border-amber-500/50 bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-200" title="Backtest trade files are missing for these strategies, so drawdown/streak/band limits are off until their backtest is re-run">{unmeasuredCount} LIMITS UNMEASURED</span>{/if}
					{#if !historical}<a class="inline-flex min-h-8 items-center text-sc-accent hover:underline" href="/risk?scope=live&portfolio=decisions&stage=probation#portfolio">Review sizing →</a>{/if}
					{#if collapsible}
						<button type="button" class="ml-auto text-[11px] text-amber-100/80 underline hover:text-amber-100" on:click={() => (showAll = !showAll)} data-testid="desk-probation-toggle">
							{showAll ? 'Show fewer' : `Show all ${rows.length}`}
						</button>
					{/if}
				</div>
				<div class={`grid gap-1 ${showAll && collapsible ? 'max-h-[340px] overflow-y-auto pr-1' : ''}`}>
				{#each visibleRows as row (row.strategy_id)}
					<a
						href={href(row.strategy_id)}
						class={`grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2 rounded px-1 py-0.5 text-[12px] ${rowTone(row.verdict)}`}
						title={row.verdict_detail ?? ''}
						data-testid="desk-probation-row"
						data-verdict={row.verdict ?? ''}
					>
						<span class="flex min-w-0 items-center gap-2">
							<ProbationBadge state={row.state} sizePct={row.size_pct} compact />
							<span class="font-plex-mono text-sc-ink">{row.display_id}</span>
							<span class="truncate text-sc-ink2">{row.name} · {row.symbol} {row.timeframe}</span>
						</span>
						<span class="flex items-center gap-3 font-plex-mono text-[11px]">
							<span class="text-sc-ink2">{row.live_trades}/{graduateAt} trades</span>
							{#if row.live_return_pct == null}
								<span class="text-amber-200">Unknown{row.unresolved_trades ? ` · ${row.unresolved_trades} unresolved` : ''}</span>
							{:else}
								<span class={row.live_return_pct < 0 ? 'text-red-300' : 'text-sc-ink'}>{row.live_return_pct > 0 ? '+' : ''}{row.live_return_pct.toFixed(2)}%</span>
							{/if}
							{#if row.verdict === 'ready'}<span class="rounded bg-emerald-500/25 px-1.5 text-[10.5px] font-semibold text-emerald-200">Ready for full size</span>
							{:else if row.verdict === 'failed'}<span class="rounded bg-red-500/25 px-1.5 text-[10.5px] font-semibold text-red-200">Failed: back to paper recommended</span>
							{:else if row.verdict === 'unmeasured'}<span class="rounded bg-amber-500/25 px-1.5 text-[10.5px] font-semibold text-amber-200">Limits can't be checked</span>
							{:else if row.verdict === 'step'}<span class="rounded bg-sky-500/20 px-1.5 text-[10.5px] font-semibold text-sky-200">Next size earned</span>{/if}
							{#if row.triggers.length}<span class="text-red-300" title={row.triggers.map((t) => t.label).join(', ')}>⚠ {row.triggers.length}</span>{/if}
						</span>
					</a>
				{/each}
				</div>
				{#if hiddenRowsCount > 0}
					<div class="flex items-center gap-2 pt-0.5 text-[11px] text-sc-ink3">
						<span>+ {hiddenRowsCount} more on probation{actionableRows.length ? ' (showing those needing action)' : ''}</span>
						<button type="button" class="underline hover:text-sc-ink" on:click={() => (showAll = true)}>Show all {rows.length}</button>
					</div>
				{/if}
			</div>
		{/if}
		{#if ready.length && !historical}
			<div class="grid gap-1 rounded-lg border border-sc-line bg-sc-panel px-3 py-2 text-[12px]">
				<div class="flex flex-wrap items-center gap-2">
					<span class="rounded border border-emerald-600/60 bg-emerald-600/15 px-1.5 py-0.5 text-[10px] text-emerald-200">READY</span>
					<span class="text-sc-ink">{ready.length} paper strateg{ready.length === 1 ? 'y is' : 'ies are'} ready for probation</span>
					<span class="text-sc-ink3">{auto?.auto_entry ? '· they start by themselves at the next check' : '· start each one on its page'}</span>
					<button type="button" class="text-[11px] text-sc-ink3 underline hover:text-sc-ink" on:click={() => (showReady = !showReady)}>{showReady ? 'Hide' : 'Show'}</button>
				</div>
				{#if showReady}
					{#each ready as row (row.strategy_id)}
						<a href={href(row.strategy_id)} class="flex gap-2 rounded px-1 py-0.5 hover:bg-sc-hover" data-testid="desk-probation-ready">
							<span class="font-plex-mono text-sc-ink">{row.display_id}</span>
							<span class="truncate text-sc-ink2">{row.name} · {row.symbol} {row.timeframe}</span>
							<span class="ml-auto text-sc-ink3">{row.home_coin ?? row.symbol} · {row.confirmation.matched}/{row.need_trades ?? '—'} paper trades</span>
						</a>
					{/each}
				{/if}
			</div>
		{/if}
	</section>
{/if}
