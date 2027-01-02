<script lang="ts">
	/** Strategy list: state, the open position's P&L, the lifetime result, a plain reason, the next bar and the equity curve. */
	import { createEventDispatcher } from 'svelte';
	import type { LiveFleet } from '$lib/api/dashboard';
	import type { DeskMode } from '$lib/api/desk';
	import type { LifecycleStrategy } from '$lib/api';
	import { buildStrategyHref } from '$lib/utils/strategyLinks';
	import { describeRefusal } from '$lib/utils/tradingDesk/describe';
	import { ago, cap1, fmtDateTime, fmtDay, fmtPct, fmtPx, fmtQty, fmtTime, fmtUsd, lastBarClose, toneClass } from '$lib/utils/tradingDesk/format';
	import { legAsset } from '$lib/utils/tradingDesk/position';
	import { paperSameBarWaitAt, STATE_LABEL, type DeskRow, type RailFilter } from '$lib/utils/tradingDesk/rows';
	import { metrics, rankedRows, strategyValue, type Metric } from '$lib/utils/tradingDesk/portfolio';
	import { closeBreakdown } from '$lib/utils/tradingDesk/stats';
	import DeskCoin from './DeskCoin.svelte';
	import DeskIcon from './DeskIcon.svelte';
	import DeskSparkline from './DeskSparkline.svelte';
	import ProbationBadge from '$lib/components/probation/ProbationBadge.svelte';
	import type { ProbationOverviewRow } from '$lib/api/probation';


	export let showFilters = true;
	export let mode: DeskMode;
	export let readOnly = false;
	export let rows: DeskRow[] = [];
	export let fleet: LiveFleet | null = null;
	export let shown: DeskRow[] = [];
	export let selectedId: string | null = null;
	export let filter: RailFilter = 'all';
	export let archived: LifecycleStrategy[] = [];
	export let archivedLoading = false;
	export let selectedArchivedId: string | null = null;
	export let now = Date.now();
	/** Live strategies on probation, by strategy id: their rows carry the PROBATION badge. */
	export let probation: Map<string, ProbationOverviewRow> = new Map();

	const dispatch = createEventDispatcher<{
		select: string;
		shortcut: KeyboardEvent;
		filter: RailFilter;
		selectArchived: LifecycleStrategy;
	}>();

	let sort: Metric | '' = '';
	let descending = true;
	let query = '';
	const columns = Object.keys(metrics) as Metric[];

	function clearFilters(): void {
		query = '';
		dispatch('filter', 'all');
	}

	function rank(key: Metric): void {
		descending = key === sort ? !descending : true;
		sort = key;
	}

	function cell(value: number | null, key: Metric): string {
		if (value == null) return '—';
		if (key === 'win') return fmtPct(value * 100, 1, false);
		if (key === 'trades') return String(value);
		if (key === 'factor') return value.toFixed(2);
		return fmtUsd(value, { signed: key !== 'drawdown' });
	}

	$: returnTo = mode === 'live' ? '/live-trades' : '/paper-trades';
	$: counts = {
		all: rows.length,
		in_position: rows.filter((row) => row.state === 'in_position' || row.state === 'exit_blocked').length,
		blocked: rows.filter((row) => row.state === 'blocked' || row.state === 'stale').length,
		watching: rows.filter((row) => row.state === 'watching').length,
	};
	$: filtered = rows.filter((row) =>
		filter === 'all' ? true
			: filter === 'in_position' ? row.state === 'in_position' || row.state === 'exit_blocked'
				: filter === 'blocked' ? row.state === 'blocked' || row.state === 'stale'
					: filter === 'watching' ? row.state === 'watching' : false);
	$: shown = rankedRows(filtered.filter(row =>
		[row.asset, row.sid, row.name, row.timeframe].join(' ').toLowerCase().includes(query.trim().toLowerCase())
	), sort, descending);
	$: filters = [
		['all', 'All', counts.all],
		['in_position', 'Positions', counts.in_position],
		['blocked', 'Blocked', counts.blocked],
		['watching', 'Watching', counts.watching],
		...(mode === 'paper' ? [['archived', 'Archived', archived.length || null]] : []),
	] as Array<[RailFilter, string, number | null]>;

	function reason(row: DeskRow, mode: DeskMode, fleet: LiveFleet | null, now: number): { text: string; tone: string; status?: string } {
		if (row.session.pending_close_reconcile || row.legs.some(leg => leg.pendingClose)) {
			return { status: 'Exit pending', text: 'Exit pending · verify the venue', tone: 'text-amber-300' };
		}
		if (row.session.pending_open_reconcile || row.legs.some(leg => leg.pendingOpen || leg.entryUnconfirmed)) {
			return { status: 'Entry pending', text: 'Entry pending · verify the fill and stop', tone: 'text-amber-300' };
		}
		if (row.openPnl === null) return { status: 'Mark unavailable', text: 'Mark unavailable · refresh prices', tone: 'text-amber-300' };
		if (row.legs.length) {
			const leg = row.legs[0];
			const asset = legAsset(leg, row.asset);
			const extra = row.legs.length > 1 ? ` · +${row.legs.length - 1} leg` : '';
			if (row.state === 'exit_blocked') return { text: `Exit refused · ${cap1(leg.side)} ${fmtQty(leg.size)} ${asset}`, tone: 'text-[#f3a39d]' };
			return { text: `${cap1(leg.side)} ${fmtQty(leg.size)} ${asset} @ ${fmtPx(leg.entry)}${leg.stop !== null ? ` · stop ${fmtPx(leg.stop)}` : ''}${extra}`, tone: 'text-sc-ink2' };
		}
		if (row.state === 'stale') return { text: `Not evaluated since ${ago(row.fleet?.last_scan?.at, now)}`, tone: 'text-[#f3a39d]' };
		if (row.session.status === 'blocked' && row.session.blocked_reason) {
			return { text: row.session.blocked_reason, tone: 'text-sc-ink3' };
		}
		if (row.state === 'blocked' && row.fleet) {
			const blocked = row.fleet.blocked_entries;
			return { text: blocked.in_force_reason || blocked.last_reason || blocked.top_reason || 'Blocked', tone: 'text-sc-ink3' };
		}
		if (paperSameBarWaitAt(mode, row, fleet, now) !== null) {
			return {
				text: `Waiting for the next candle at last check · evaluated ${ago(row.fleet?.last_scan?.at, now)}`,
				tone: 'text-sc-ink2', status: 'Awaiting candle at last check',
			};
		}
		const pending = row.session.pending_signals?.[0];
		if (pending) return { text: `${pending.signal_type === 'exit' ? 'Exit' : 'Entry'} ${fmtPct(pending.distance_pct, 1, false)} away: ${pending.description}`, tone: 'text-sc-ink2' };
		return { text: `No signal at the ${fmtTime(lastBarClose(row.timeframe, now))} close`, tone: 'text-sc-ink2' };
	}

	function resultTitle(row: DeskRow): string {
		if (!row.display && row.stats.coverage) {
			const details = mode === 'live' ? closeBreakdown(row.stats) : null;
			return ['Lifetime result unavailable', row.stats.coverage, details?.amounts, details?.reason].filter(Boolean).join(' · ');
		}
		if (strategyValue(row, 'total') === null) return 'Lifetime result unavailable. Verify the position and mark.';
		const perf = row.display?.perf ?? row.perf;
		const since = perf.since !== null ? `Since ${fmtDay(perf.since)}` : 'Since inception';
		const parts = [`${since}: ${fmtUsd(perf.total, { signed: true })}`, `closed trades ${fmtUsd(perf.realized, { signed: true })}`];
		if (row.legs.length) parts.push(`open ${fmtUsd(perf.open, { signed: true })}`);
		if (perf.openCosts !== null && Math.abs(perf.openCosts) >= 0.005) parts.push(`fees and funding on open legs ${fmtUsd(perf.openCosts, { signed: true })}`);
		const book = perf.balance !== null ? ` Paper book ${fmtUsd(perf.balance, { digits: 0 })}, open P&L included. This book started with ${fmtUsd(perf.capital, { digits: 0 })}.` : '';
		const description = row.display ? `Estimated result. ${row.display.label}.${row.display.missing ? ' Missing closes excluded.' : ''}` : 'Lifetime result.';
		return `${description} ${parts.join(', ')}.${perf.returnPct !== null ? ` Return ${fmtPct(perf.returnPct, 2)} ${perf.returnBasis}.` : ''}${book}`;
	}

	function onRowKeydown(event: KeyboardEvent, onSelect: () => void): void {
		if (event.defaultPrevented || event.target !== event.currentTarget) return;
		if (event.key === 'Enter' || event.key === ' ') {
			event.preventDefault();
			onSelect();
		} else if (filter !== 'archived') dispatch('shortcut', event);
	}
</script>

<aside class="min-w-0" aria-label={mode === 'live' ? 'Live strategies' : 'Paper strategies'} data-testid="desk-rail">
	{#if showFilters}
	<div class="flex flex-wrap items-center gap-2 border-b border-sc-line py-2 text-xs text-sc-ink2">
		{#if filter !== 'archived'}
			<input class="min-w-0 flex-1 rounded-md border border-sc-line bg-sc-bg px-2.5 py-1.5" type="search" aria-label="Search strategies" placeholder="Find strategy or market" bind:value={query} />
		{/if}
		<select class="max-w-full rounded-md border border-sc-line bg-sc-bg px-2 py-1.5" aria-label="Filter strategies" value={filter} on:change={(event) => dispatch('filter', event.currentTarget.value as RailFilter)}>
			{#each filters as [key, text, count]}
				<option value={key}>{text}{count !== null ? ` (${count})` : ''}</option>
			{/each}
		</select>
		{#if filter !== 'archived'}
			<div class="mobile-sort">
				<select class="rounded-md bg-sc-bg p-1" aria-label="Sort by" bind:value={sort}>
					<option value="">Default order</option>
					{#each columns as key}<option value={key}>{metrics[key]}</option>{/each}
				</select>
				{#if sort}<button type="button" aria-label="Reverse sort" class="px-2" on:click={() => descending = !descending}>{descending ? '↓' : '↑'}</button>{/if}
			</div>
		{/if}
	</div>
	{:else if query || filter !== 'all'}
		<div class="flex flex-wrap items-center justify-between gap-2 py-2 text-xs text-sc-ink2">
			<span class="min-w-0 break-words">{filters.find(([key]) => key === filter)?.[1]}{filter !== 'archived' && query ? ` · “${query}”` : ''}</span>
			<button type="button" class="min-h-9 text-sc-accent underline" on:click={clearFilters}>Clear filters</button>
		</div>
	{/if}
	<div class="max-h-[515px] overflow-auto">
		{#if filter === 'archived'}
			{#if archivedLoading}
				<div class="px-3 py-6 text-center text-[12px] text-sc-ink3">Loading archived strategies…</div>
			{:else if archived.length === 0}
				<div class="grid justify-items-center gap-1 px-3 py-4 text-center text-[13px] text-sc-ink2">
					No archived strategies.
					{#if showFilters}<button type="button" class="min-h-9 text-sc-accent underline" on:click={clearFilters}>Clear filters</button>{/if}
				</div>
			{:else}
				{#each archived as strategy (strategy.id)}
					{@const strategyHref = buildStrategyHref(strategy.id, { returnTo })}
					<div
						role="button"
						tabindex="0"
						class={`grid w-full min-w-0 cursor-pointer grid-cols-[minmax(0,1fr)] gap-0.5 border-b border-l-2 border-sc-line px-3 py-2 text-left hover:bg-sc-hover max-lg:min-w-[250px] ${selectedArchivedId === strategy.id ? 'border-l-sc-ink bg-sc-panel2' : 'border-l-transparent'}`}
						aria-pressed={selectedArchivedId === strategy.id}
						on:click={() => dispatch('selectArchived', strategy)}
						on:keydown={(event) => onRowKeydown(event, () => dispatch('selectArchived', strategy))}
					>
						<div class="flex items-center justify-between gap-2">
							{#if strategyHref}
								<a
									href={strategyHref}
									class="font-plex-mono text-[13px] font-medium text-sc-ink hover:underline focus-visible:underline"
									title={`Open ${strategy.display_id || strategy.id} strategy container`}
									data-testid="desk-rail-strategy-link"
									on:click|stopPropagation
								>{strategy.display_id || strategy.name || strategy.id}</a>
							{:else}
								<span class="font-plex-mono text-[13px] font-medium text-sc-ink">{strategy.display_id || strategy.name || strategy.id}</span>
							{/if}
							<span class="font-plex-cond text-[10.5px] font-semibold uppercase tracking-[0.08em] text-[#f2956f]">{String(strategy.state || '').replace(/_/g, ' ')}</span>
						</div>
						<span class="text-[11.5px] text-sc-ink3">{strategy.symbol || '—'} · {fmtDateTime(strategy.updated_at)}</span>
						<span class="truncate text-[12px] text-sc-ink2" title={strategy.blocked_reason ?? ''}>{describeRefusal(strategy.blocked_reason).short}</span>
					</div>
				{/each}
			{/if}
		{:else if shown.length === 0}
			{#if rows.length || query || filter !== 'all'}
				<div class="grid justify-items-center gap-1 px-3 py-4 text-center text-[13px] text-sc-ink2">
					No strategy matches this filter.
					{#if showFilters}<button type="button" class="min-h-9 text-sc-accent underline" on:click={clearFilters}>Clear filters</button>{/if}
				</div>
			{/if}
		{:else}
			<div class="score headings sticky top-0 z-10 bg-sc-panel">
				<button type="button" class="text-left" on:click={() => sort = ''}>Strategy</button>
				{#each columns as key}
					<button type="button" class="whitespace-nowrap text-right hover:text-sc-ink" aria-pressed={sort === key} on:click={() => rank(key)}>
						{metrics[key]} <span aria-hidden="true" class="text-sc-ink4">{sort === key ? descending ? '↓' : '↑' : '↕'}</span>
					</button>
				{/each}
			</div>
			{#each shown as row (row.session.id)}
				{@const why = reason(row, mode, fleet, now)}
				{@const href = buildStrategyHref(row.sid, { returnTo })}
				{@const total = strategyValue(row, 'total')}
				{@const display = row.display}
				{@const perf = display?.perf ?? row.perf}
				{@const totalDescription = resultTitle(row)}
				<div role="button" tabindex="0" class="score strategy hover:bg-sc-hover" aria-pressed={selectedId === row.session.id}
					title={why.text + (display || row.stats.coverage ? ' · ' + totalDescription : '')}
					data-session-id={row.session.id} data-testid="desk-rail-item" on:click={() => dispatch('select', row.session.id)}
					on:keydown={(event) => onRowKeydown(event, () => dispatch('select', row.session.id))}>
					<div class="identity">
						<DeskCoin asset={row.asset} />
						<div class="min-w-0 text-left">
						<div class="truncate font-semibold text-sc-ink" title={row.name}>{row.name}</div>
						<div class="flex flex-wrap items-center gap-x-1 text-[11.5px] text-sc-ink3">
							{#if href}
								<a class="text-sc-accent hover:underline" {href} data-testid="desk-rail-strategy-link" on:click|stopPropagation>{row.sid}</a>
							{:else}{row.sid}{/if}
							<span>{row.asset} · {row.timeframe}</span>
							{#if row.state === 'in_position' && row.legs.length === 1 && why.tone === 'text-sc-ink2'}
								<span class={row.legs[0].side === 'long' ? 'text-[#53deb1]' : 'text-[#ff8291]'} title={why.text}>· {cap1(row.legs[0].side)}</span>
							{:else}
								<span class={why.tone} title={why.text}>· {why.status ?? STATE_LABEL[row.state]}</span>
							{/if}
							{#if !readOnly && probation.get(row.sid)}
								{@const p = probation.get(row.sid)}
								<ProbationBadge state={p?.state ?? 'active'} sizePct={p?.size_pct ?? null} compact />
							{/if}
						</div>
						{#if mode === 'paper' && row.stats.coverage}
							<div class="text-xs text-sc-ink3">{row.stats.coverage}</div>
						{/if}
						</div>
					</div>
					{#each columns as key}
						{@const value = strategyValue(row, key)}
						<div class="number" data-label={metrics[key]} data-testid={key === 'open' ? 'desk-rail-open' : key === 'total' ? 'desk-rail-result' : undefined}
							title={key === 'total' ? totalDescription : display && key !== 'open' ? `${metrics[key]} · ${display.label}` : metrics[key]}>
							{#if key === 'total' && total !== null && perf.curve.length > 1}
								<span class="trend"><DeskSparkline points={perf.curve.map(point => point.value - perf.base)} label={`${row.sid} ${display ? 'estimated ' : ''}P&L since inception`} /></span>
							{/if}
							<span class={key === 'total' || key === 'open' ? toneClass(value) : 'text-sc-ink2'}>
								{#if key === 'trades' && display?.missing}
									{perf.trades}/{row.stats.n}
								{:else if key === 'factor' && mode === 'live' && perf.winRate !== null && perf.wins && !perf.losses}
									No losses
								{:else}
									{key === 'total' && value !== null && display ? '≈' : ''}{cell(value, key)}
								{/if}
							</span>
						</div>
					{/each}
				</div>
			{/each}
		{/if}
	</div>
	{#if filter !== 'archived' && shown.length}
		<details class="border-t border-sc-line py-3 text-xs text-sc-ink3">
			<summary class="foot">
				<span>Since launch · {shown.some(row => row.stats.historyGap) ? 'History incomplete' : `${shown.reduce((sum,row) => sum+row.perf.trades,0)} closed trades`}</span>
				<span>Metrics <DeskIcon name="info" size={13} /></span>
			</summary>
			<p class="mt-2">Total P&amp;L includes closed trades and open P&amp;L{mode === 'paper' ? ', including costs charged to the book' : ''}. Win rate and profit factor use closed trades. Max DD is the largest decline from a running peak, including the current mark.</p>
			{#if mode === 'live'}
				<p class="mt-2">≈ marks rows that include estimated exits or costs. Trade counts such as 2/3 show how many closes contributed to the estimate. Open P&amp;L uses the current mark. Gross amounts exclude costs and stay separate from net results.</p>
			{/if}
		</details>
	{/if}
</aside>

<style>
	aside{container-type:inline-size}
	.identity,.foot,.foot span{display:flex;align-items:center;min-width:0;gap:10px}
	.foot{cursor:pointer;justify-content:space-between;font-size:11.5px}
	.foot span{gap:6px}
	.identity a {order:2;color:var(--muted);font-size:10px}
	.identity a:hover{color:var(--desk-accent)}
	.score.strategy{min-height:58px}
	.score.headings{min-height:42px;font-weight:400}
	.headings button{font-weight:400}
	.number:last-child span{color:var(--muted)}
	.score{display:grid;grid-template-columns:minmax(155px,1fr) minmax(100px,1fr) 94px 66px 50px 80px 78px;gap:6px;align-items:center;padding:9px 7px;font-size:12px;font-variant-numeric:tabular-nums}
	.headings{color:#a2a4b4;font-size:11px}
	.strategy{border-top:1px solid #ffffff12;cursor:pointer}
	.strategy[aria-pressed=true]{background:var(--desk-selected);box-shadow:inset 2px 0 var(--desk-accent)}
	.number{display:flex;align-items:center;justify-content:flex-end;gap:8px;overflow-wrap:anywhere;text-align:right}
	.number:nth-child(2){font-weight:600}
	.mobile-sort,.trend{display:none}
	@container (min-width:778px){.trend{display:block}.score{grid-template-columns:minmax(173px,1fr) 160px 88px 68px 51px 83px 78px}}
	@container (min-width:890px){.score{font-size:13px;grid-template-columns:minmax(207px,1fr) 181px 100px 76px 64px 100px 82px}.headings{font-size:12px}}
	@container (min-width:620px) and (max-width:777px){
		.score{grid-template-columns:minmax(149px,1fr) 86px 80px 60px 42px 70px 67px;gap:4px;padding-inline:5px;font-size:11.5px}
		.headings{font-size:10.5px}
		.identity{gap:6px}
		.identity :global(svg){width:23px}
	}
	@container (max-width:619px){
		.headings{display:none}
		.identity{gap:6px}
		.identity :global(svg){width:22px}
		.mobile-sort{display:flex}
		.score{grid-template-columns:1.15fr 1fr .75fr 1.1fr 1fr;gap:9px 4px;padding:10px}
		.score>div:first-child{grid-column:1 / 4}
		.number:nth-child(2){grid-column:4 / 6}
		.number{display:block;min-width:0}
		.number:nth-child(3){text-align:left}
		.number::before{display:block;content:attr(data-label);color:#a4a9b8;font-size:11px;font-weight:400}
	}
	@container (max-width:370px){.score{font-size:11px;padding:8px}.number::before{font-size:10px}}
</style>
