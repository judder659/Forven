<script lang="ts">
	/** Strategy list: state, the open position's P&L, the lifetime result, a plain reason, the next bar and the equity curve. */
	import { createEventDispatcher } from 'svelte';
	import type { DeskMode } from '$lib/api/desk';
	import type { LifecycleStrategy } from '$lib/api';
	import { buildStrategyHref } from '$lib/utils/strategyLinks';
	import { describeRefusal, tradeModeLabel } from '$lib/utils/tradingDesk/describe';
	import { ago, cap1, dur, durShort, fmtDateTime, fmtDay, fmtPct, fmtPx, fmtQty, fmtTime, fmtUsd, lastBarClose, nextBarClose, toneClass } from '$lib/utils/tradingDesk/format';
	import { legAsset } from '$lib/utils/tradingDesk/position';
	import { STATE_LABEL, type DeskRow, type RailFilter } from '$lib/utils/tradingDesk/rows';
	import DeskSparkline from './DeskSparkline.svelte';
	import ProbationBadge from '$lib/components/probation/ProbationBadge.svelte';
	import type { ProbationOverviewRow } from '$lib/api/probation';


	export let mode: DeskMode;
	export let rows: DeskRow[] = [];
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
		filter: RailFilter;
		selectArchived: LifecycleStrategy;
	}>();

	const CHIP: Record<string, string> = {
		exit_blocked: 'border-[#e5574f]/50 text-[#f3a39d]',
		stale: 'border-[#e5574f]/50 text-[#f3a39d]',
		in_position: 'border-[#8fb0ff]/45 text-[#8fb0ff]',
		blocked: 'border-[#e7b24a]/45 text-[#e7b24a]',
		watching: 'border-sc-line2 text-sc-ink2',
	};

	$: returnTo = mode === 'live' ? '/live-trades' : '/paper-trades';
	$: counts = {
		all: rows.length,
		in_position: rows.filter((row) => row.state === 'in_position' || row.state === 'exit_blocked').length,
		blocked: rows.filter((row) => row.state === 'blocked' || row.state === 'stale').length,
		watching: rows.filter((row) => row.state === 'watching').length,
	};
	$: shown = rows.filter((row) =>
		filter === 'all' ? true
			: filter === 'in_position' ? row.state === 'in_position' || row.state === 'exit_blocked'
				: filter === 'blocked' ? row.state === 'blocked' || row.state === 'stale'
					: filter === 'watching' ? row.state === 'watching' : false);
	$: filters = [
		['all', 'All', counts.all],
		['in_position', 'Positions', counts.in_position],
		['blocked', 'Blocked', counts.blocked],
		['watching', 'Watching', counts.watching],
		...(mode === 'paper' ? [['archived', 'Archived', archived.length || null]] : []),
	] as Array<[RailFilter, string, number | null]>;

	function reason(row: DeskRow): { text: string; tone: string } {
		if (row.session.pending_close_reconcile || row.legs.some(leg => leg.pendingClose)) {
			return { text: 'Exit pending · verify the venue', tone: 'text-amber-300' };
		}
		if (row.session.pending_open_reconcile || row.legs.some(leg => leg.pendingOpen || leg.entryUnconfirmed)) {
			return { text: 'Entry pending · verify the fill and stop', tone: 'text-amber-300' };
		}
		if (row.openPnl === null) return { text: 'Mark unavailable · refresh prices', tone: 'text-amber-300' };
		if (row.legs.length) {
			const leg = row.legs[0];
			const asset = legAsset(leg, row.asset);
			const extra = row.legs.length > 1 ? ` · +${row.legs.length - 1} leg` : '';
			if (row.state === 'exit_blocked') return { text: `Exit refused · ${cap1(leg.side)} ${fmtQty(leg.size)} ${asset}`, tone: 'text-[#f3a39d]' };
			return { text: `${cap1(leg.side)} ${fmtQty(leg.size)} ${asset} @ ${fmtPx(leg.entry)}${leg.stop !== null ? ` · stop ${fmtPx(leg.stop)}` : ''}${extra}`, tone: 'text-sc-ink2' };
		}
		if (row.state === 'stale') return { text: `Not evaluated since ${ago(row.fleet?.last_scan?.at, now)}`, tone: 'text-[#f3a39d]' };
		if (row.session.status === 'blocked' && row.session.blocked_reason) {
			return { text: describeRefusal(row.session.blocked_reason).short, tone: 'text-[#e7b24a]' };
		}
		if (row.state === 'blocked' && row.fleet) {
			const blocked = row.fleet.blocked_entries;
			return { text: `${blocked.count} entries refused in ${blocked.window_days}d · last ${ago(blocked.last_at, now)}`, tone: 'text-[#e7b24a]' };
		}
		const pending = row.session.pending_signals?.[0];
		if (pending) return { text: `${pending.signal_type === 'exit' ? 'Exit' : 'Entry'} ${fmtPct(pending.distance_pct, 1, false)} away: ${pending.description}`, tone: 'text-sc-ink2' };
		return { text: `No signal at the ${fmtTime(lastBarClose(row.timeframe, now))} close`, tone: 'text-sc-ink2' };
	}

	/** P&L of the position open right now, all legs: dollars and the price move against entry. Null when flat. */
	function openResult(row: DeskRow): { pnl: number; pct: number | null } | null {
		if (!row.legs.length || row.openPnl === null) return null;
		const pnl = row.perf.open;
		const notional = row.legMath.length === row.legs.length
			? row.legs.reduce((sum, leg) => sum + Math.abs(leg.entry * leg.size), 0)
			: 0;
		return { pnl, pct: notional > 0 ? (pnl / notional) * 100 : null };
	}

	function openTitle(row: DeskRow): string {
		const open = openResult(row);
		if (!open) return 'No open position';
		const legs = row.legs.length > 1 ? ` across ${row.legs.length} legs` : '';
		return `Open position${legs}: ${fmtUsd(open.pnl, { signed: true })} at the current mark${open.pct !== null ? ` (${fmtPct(open.pct, 2)} against entry)` : ''}, before fees and funding.`;
	}

	function resultTitle(row: DeskRow): string {
		const perf = row.perf;
		const since = perf.since !== null ? `Since ${fmtDay(perf.since)}` : 'Since inception';
		const parts = [`${since}: ${fmtUsd(perf.total, { signed: true })}`, `closed trades ${fmtUsd(perf.realized, { signed: true })}`];
		if (row.legs.length) parts.push(`open ${fmtUsd(perf.open, { signed: true })}`);
		if (Math.abs(perf.openCosts) >= 0.005) parts.push(`fees and funding on open legs ${fmtUsd(perf.openCosts, { signed: true })}`);
		const book = perf.balance !== null ? ` Paper book ${fmtUsd(perf.balance, { digits: 0 })}, open P&L included; every paper strategy starts with ${fmtUsd(perf.capital, { digits: 0 })}.` : '';
		return `Lifetime result. ${parts.join(', ')}.${perf.returnPct !== null ? ` Return ${fmtPct(perf.returnPct, 2)} ${perf.returnBasis}.` : ''}${book}`;
	}

	function onRowKeydown(event: KeyboardEvent, onSelect: () => void): void {
		if (event.target !== event.currentTarget) return;
		if (event.key === 'Enter' || event.key === ' ') {
			event.preventDefault();
			onSelect();
		}
	}
</script>

<aside class="flex min-w-0 flex-col overflow-hidden rounded-md border border-sc-line bg-sc-panel" aria-label={mode === 'live' ? 'Live strategies' : 'Paper strategies'} data-testid="desk-rail">
	<div class="flex flex-wrap items-center gap-2 border-b border-sc-line px-3 py-2">
		<h2 class="text-[13px] font-semibold text-sc-ink">{mode === 'live' ? 'Live strategies' : 'Paper strategies'}</h2>
		<span class="text-[12px] text-sc-ink3">{rows.length} {mode} · {counts.in_position} in position</span>
	</div>
	<div class="flex flex-wrap gap-1.5 border-b border-sc-line px-3 py-2" role="group" aria-label="Filter strategies">
		{#each filters as [key, text, count]}
			<button
				type="button"
				class={`rounded-full border px-2.5 py-px text-[12px] ${filter === key ? 'border-sc-ink4 bg-sc-raise text-sc-ink' : 'border-sc-line2 text-sc-ink3 hover:text-sc-ink2'}`}
				aria-pressed={filter === key}
				on:click={() => dispatch('filter', key)}
			>{text}{#if count !== null}<span class="ml-1 font-plex-mono text-[11px] text-sc-ink4">{count}</span>{/if}</button>
		{/each}
	</div>
	<div class="max-h-[780px] min-h-0 flex-1 overflow-y-auto overflow-x-hidden max-lg:flex max-lg:max-h-none max-lg:overflow-x-auto">
		{#if filter === 'archived'}
			{#if archivedLoading}
				<div class="px-3 py-6 text-center text-[12px] text-sc-ink3">Loading archived strategies…</div>
			{:else if archived.length === 0}
				<div class="px-3 py-6 text-center text-[12px] text-sc-ink3">No archived strategies.</div>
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
			<div class="px-3 py-6 text-center text-[12px] text-sc-ink3">
				{rows.length === 0 ? (mode === 'live' ? 'No deployed strategies.' : 'No strategy is in paper right now.') : 'No strategy matches this filter.'}
			</div>
		{:else}
			{#each shown as row (row.session.id)}
				{@const why = reason(row)}
				{@const perf = row.perf}
				{@const open = openResult(row)}
				{@const strategyHref = buildStrategyHref(row.sid, { returnTo })}
				<div
					role="button"
					tabindex="0"
					class={`grid w-full min-w-0 cursor-pointer grid-cols-[minmax(0,1fr)] gap-0.5 border-b border-l-2 border-sc-line px-3 py-2.5 text-left hover:bg-sc-hover max-lg:min-w-[250px] max-lg:border-b-0 max-lg:border-r ${selectedId === row.session.id ? 'border-l-sc-ink bg-sc-panel2' : 'border-l-transparent'}`}
					aria-pressed={selectedId === row.session.id}
					data-testid="desk-rail-item"
					on:click={() => dispatch('select', row.session.id)}
					on:keydown={(event) => onRowKeydown(event, () => dispatch('select', row.session.id))}
				>
					<div class="flex items-center justify-between gap-2">
						<span class="flex min-w-0 items-center gap-1.5">
							{#if strategyHref}
								<a
									href={strategyHref}
									class="font-plex-mono text-[13px] font-medium text-sc-ink hover:underline focus-visible:underline"
									title={`Open ${row.sid} strategy container`}
									data-testid="desk-rail-strategy-link"
									on:click|stopPropagation
								>{row.sid}</a>
							{:else}
								<span class="font-plex-mono text-[13px] font-medium text-sc-ink">{row.sid}</span>
							{/if}
							{#if probation.get(row.sid)}{@const p = probation.get(row.sid)}<ProbationBadge state={p?.state ?? 'active'} sizePct={p?.size_pct ?? null} compact />{/if}
						</span>
						<span class={`inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 font-plex-cond text-[10.5px] font-semibold uppercase tracking-[0.08em] ${CHIP[row.state]}`}>
							<i class="inline-block h-1.5 w-1.5 rounded-full bg-current"></i>{STATE_LABEL[row.state]}
						</span>
					</div>
					<div class="flex items-baseline justify-between gap-2">
						<span class="min-w-0 truncate text-[12px] text-sc-ink2">{row.name}</span>
						{#if open}
							<span class={`shrink-0 whitespace-nowrap font-plex-mono text-[12px] font-medium ${toneClass(open.pnl)}`} title={openTitle(row)} data-testid="desk-rail-open">
								{fmtUsd(open.pnl, { signed: true })}{#if open.pct !== null}<span class="ml-1 text-[11px] font-normal">{fmtPct(open.pct, 1)}</span>{/if}
							</span>
						{:else}
							<span class="shrink-0 font-plex-mono text-[12px] text-sc-ink4" title={row.legs.length ? 'Open P&L unavailable' : 'No open position'} data-testid="desk-rail-open">—</span>
						{/if}
					</div>
					<div class="flex items-baseline justify-between gap-2 text-[11.5px] text-sc-ink3">
						<span class="min-w-0 truncate">{row.asset} · {row.timeframe} · {tradeModeLabel(row.session.trade_mode)} · {row.session.leverage ?? 1}×</span>
						<span class="shrink-0 whitespace-nowrap" title={resultTitle(row)} data-testid="desk-rail-result">Lifetime <b class={`font-plex-mono font-medium ${toneClass(perf.total)}`}>{fmtUsd(perf.total, { signed: true })}</b>{#if perf.returnPct !== null}<span class={`ml-1 font-plex-mono text-[11px] ${toneClass(perf.total)}`}>{fmtPct(perf.returnPct, 1)}</span>{/if}</span>
					</div>
					<span class={`min-w-0 break-words text-[12px] ${why.tone}`} title={why.text}>{#each why.text.split(' · ') as part, i}{#if i} · {/if}<span class={part.length <= 28 ? 'whitespace-nowrap' : ''}>{part}</span>{/each}</span>
					<div class="mt-0.5 grid grid-cols-[minmax(0,1fr)_76px_auto] items-center gap-2 text-[11.5px] text-sc-ink3">
						<span class="whitespace-nowrap" title={`The next ${row.timeframe} bar closes in ${dur(nextBarClose(row.timeframe, now) - now)}`}>Next bar <b class="font-plex-mono font-medium text-sc-ink2">{durShort(nextBarClose(row.timeframe, now) - now)}</b></span>
						<DeskSparkline points={perf.curve.map((point) => point.value - perf.base)} label={`${row.sid} ${mode} P&L since inception`} />
						<span class="whitespace-nowrap text-right" title={perf.trades ? `${perf.wins} winning trade${perf.wins === 1 ? '' : 's'} of ${perf.trades} closed (${fmtPct((perf.wins / perf.trades) * 100, 0, false)})` : 'No closed trades yet'}>{perf.trades ? `${perf.wins} of ${perf.trades} won` : 'No trades'}</span>
					</div>
				</div>
			{/each}
		{/if}
	</div>
</aside>
