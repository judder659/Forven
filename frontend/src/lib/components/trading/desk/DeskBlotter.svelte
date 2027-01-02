<script lang="ts" context="module">
	export type BlotTab = 'strategies' | 'positions' | 'orders' | 'fills' | 'decisions' | 'performance' | 'risk';
	export type BlotScope = 'strategy' | 'all';
</script>

<script lang="ts">
	/** Positions, resting orders (live) or watched levels (paper), fills, decisions, performance and risk. */
	import { createEventDispatcher, tick } from 'svelte';
	import type { ForvenEquityHistory, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet } from '$lib/api/dashboard';
	import type { DeskFill, DeskMode, JournalEvent } from '$lib/api/desk';
	import { cap1, dur, fmtPct, fmtPx, fmtQty, fmtUsd, toneClass } from '$lib/utils/tradingDesk/format';
	import { legAsset } from '$lib/utils/tradingDesk/position';
	import { riskToStop } from '$lib/utils/tradingDesk/portfolio';
	import DeskCoin from './DeskCoin.svelte';
	import type { DeskRow } from '$lib/utils/tradingDesk/rows';
	import DeskIcon from './DeskIcon.svelte';
	import DeskFillsTable from './DeskFillsTable.svelte';
	import DeskJournalList from './DeskJournalList.svelte';
	import DeskPerformance from './DeskPerformance.svelte';
	import type { FillHistory } from '$lib/utils/tradingDesk/stats';
	import DeskRiskPanel from './DeskRiskPanel.svelte';

	export let filters = false;
	export let sessionsVerified = true;
	export let mode: DeskMode;
	export let readOnly = false;
	export let network: 'mainnet' | 'testnet' | null = null;
	export let rows: DeskRow[] = [];
	export let fills: DeskFill[] = [];
	export let fillHistory: FillHistory = 'complete';
	export let journal: JournalEvent[] = [];
	export let journalDays = 30;
	export let journalNote = '';
	export let canRetryJournal = false;
	export let fleet: LiveFleet | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let equity: ForvenEquityHistory | null = null;
	export let selectedSid: string | null = null;
	export let selectedSessionId: string | null = null;
	export let tab: BlotTab = 'fills';
	export let scope: BlotScope = 'all';
	export let busy = false;
	export let now = Date.now();

	let moreViews = false;
	let tablist: HTMLDivElement;

	async function toggleViews(): Promise<void> {
		moreViews = !moreViews;
		await tick();
		if (moreViews) tablist.querySelector<HTMLButtonElement>('.secondary')?.focus();
	}

	const dispatch = createEventDispatcher<{ retryJournal: void; shortcut: KeyboardEvent; tab: BlotTab; scope: BlotScope; select: string; close: string }>();

	$: scopedRows = scope === 'strategy' ? rows.filter((row) => row.session.id === selectedSessionId) : rows;
	$: scopedFills = scope === 'strategy' ? fills.filter((fill) => fill.strategy_id === selectedSid) : fills;
	$: historyNote = fillHistory === 'loading' ? 'Loading fills…'
		: fillHistory === 'unavailable' ? 'Fill history unavailable. Previously loaded fills may be out of date.'
		: fillHistory === 'truncated' ? `Only the latest ${fills.length} trades are loaded.` : '';
	$: scopedJournal = scope === 'strategy' ? journal.filter((event) => event.strategy_id === selectedSid) : journal;
	$: positions = scopedRows.flatMap((row) => row.legs.map((leg, index) => ({ row, leg, math: row.legMath[index] })));
	$: orders = positions.flatMap(({ row, leg, math }) => leg.entryUnconfirmed || leg.pendingOpen || leg.pendingClose ? [] : [
		...(leg.stop !== null ? [{ row, leg, type: 'Stop', trigger: leg.stop, dist: math?.stopDistPct ?? null }] : []),
		...(leg.takeProfit !== null ? [{ row, leg, type: 'Take profit', trigger: leg.takeProfit, dist: math?.targetDistPct ?? null }] : []),
	]);
	$: tabs = [
		['positions', readOnly ? 'Strategy positions' : 'Positions', sessionsVerified ? positions.length : null],
		['orders', 'Orders', sessionsVerified ? orders.length : null],
		['strategies', 'Strategies', sessionsVerified ? rows.length : null],
		['decisions', 'Activity', null],
		['fills', 'Fills', historyNote ? null : scopedFills.length],
		['performance', 'Performance', null],
		['risk', 'Risk', null],
	] as Array<[BlotTab, string, number | null]>;
	$: scopeLabel = scope === 'strategy' ? selectedSid ?? '' : '';

</script>

<section class="min-w-0 overflow-hidden rounded-xl border border-sc-line bg-sc-panel" aria-label="Blotter" data-testid="desk-blotter">
	<div class="book-head">
		<div bind:this={tablist} class="tabs" class:expanded={moreViews} role="tablist" aria-label="Blotter">
			{#each tabs as [key, text, count], index}
				<button type="button" role="tab" data-tab={key} class:secondary={index >= 4}
					on:keydown={(event) => dispatch('shortcut', event)} aria-selected={tab === key} on:click={() => dispatch('tab', key)}>
					{text}{#if count !== null}<span>{count}</span>{/if}
				</button>
			{/each}
		</div>
		<div class="tools">
			<button class="more" type="button" aria-expanded={moreViews} on:click={toggleViews}>
				{moreViews ? 'Fewer views' : 'More views'} <DeskIcon name="down" size={13} />
			</button>
			{#if tab === 'strategies'}
				<button class="filter" type="button" aria-expanded={filters} on:click={() => filters = !filters}>
					<DeskIcon name="filter" size={15} /> Filters
				</button>
			{/if}
		</div>
	</div>
	{#if tab !== 'strategies' && (selectedSessionId || scope === 'strategy')}
	<div class="scope">
		<span>{scope === 'strategy' ? selectedSid || 'No strategy selected' : mode === 'paper' ? 'All paper strategies' : 'All live strategies'}</span>
		<div class="inline-flex rounded-lg border border-sc-line2 bg-sc-bg p-[3px]" role="group" aria-label="Scope">
			<button type="button" class={`px-2.5 py-0.5 text-[12px] ${scope === 'strategy' ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink3'}`} aria-pressed={scope === 'strategy'} on:click={() => dispatch('scope', 'strategy')}>This strategy</button>
			<button type="button" class={`px-2.5 py-0.5 text-[12px] ${scope === 'all' ? 'bg-sc-raise text-sc-ink' : 'text-sc-ink3'}`} aria-pressed={scope === 'all'} on:click={() => dispatch('scope', 'all')}>All {mode}</button>
		</div>
	</div>
	{/if}

	{#if readOnly && tab !== 'strategies'}
		<p class="border-b border-sc-line px-3 py-1.5 text-[12px] text-sc-ink3">Strategy records · Open Desk controls and expand Exchange details for current wallet positions, orders and fills.</p>
	{/if}
	<div class:populated={rows.length > 0}>
		{#if tab === 'strategies'}
			<slot />
		{:else if scope === 'strategy' && !selectedSessionId}
			<p class="px-2 py-5 text-center text-sm text-sc-ink2">Select an active strategy or switch to All {mode}.</p>
		{:else if !sessionsVerified && (tab === 'positions' || tab === 'orders') && !positions.length}
			<p class="px-2 py-5 text-center text-sm text-amber-300">Waiting for current position records.</p>
		{:else if tab === 'positions'}
			{#if positions.length === 0}
				<div class="grid gap-1 px-4 py-7 text-center text-[12.5px] text-sc-ink3"><b class="font-medium text-sc-ink2">No open {readOnly ? 'strategy' : mode} positions</b>{scope === 'strategy' ? `for ${selectedSid}. ` : ''}{#if !readOnly}Positions appear here the moment a fill lands{mode === 'live' ? ', with their exchange stop' : ''}.{/if}</div>
			{:else}
				<div class="table-wrap max-h-[460px] overflow-auto">
					<table class="w-full border-collapse tabular-nums" data-testid="desk-positions">
						<thead><tr>
							<th>Market</th><th class="strategy">Strategy</th><th>Side</th>
							<th class="details">Entry</th><th>Mark price</th><th class="details">Stop / Target</th>
							<th class="details">Risk to stop</th><th>Open P&amp;L</th><th></th>
						</tr></thead>
						<tbody>
							{#each positions as { row, leg, math } (`${row.session.id}-${leg.id}`)}
								{@const asset = legAsset(leg, row.asset)}
								<tr class:current={row.session.id === selectedSessionId} on:click={() => dispatch('select', row.session.id)}>
									<td>
										<button class="market" type="button" aria-label={`Show ${asset} · ${row.sid}`}>
											<DeskCoin {asset} size={25} />
											<span>{asset}<small>{leg.entryUnconfirmed ? 'Requested ' : ''}{fmtQty(leg.size)}</small></span>
										</button>
										<small class="compact-id">{row.sid}</small>
									</td>
									<td class="strategy"><div title={row.name}>{row.name}</div><small>{row.sid} · {row.timeframe}</small></td>
									<td>
										<span class:long={leg.side === 'long'} class:short={leg.side === 'short'}>{cap1(leg.side)}</span>
										<small>{mode === 'live' ? leg.book ?? 'main' : 'paper'}</small>
									</td>
									<td class="details">{leg.entryUnconfirmed ? 'Pending' : fmtPx(leg.entry)}<small>{math?.heldMs != null ? dur(math.heldMs) : '—'}</small></td>
									<td>{fmtPx(math?.mark)}<small>{fmtUsd(math?.notional)}</small></td>
									<td class="details">{leg.pendingOpen ? 'Verify' : fmtPx(leg.stop)}<small>{fmtPx(leg.takeProfit)}</small></td>
									<td class="details">{fmtUsd(riskToStop(leg, math))}</td>
									<td class={toneClass(math?.pnl)}><b>{fmtUsd(math?.pnl, { signed: true })}</b><small>{math?.r != null ? math.r.toFixed(2) + 'R' : '—'}</small></td>
									<td>
										{#if !readOnly && leg.primary && !leg.pendingClose && !row.session.pending_close_reconcile}
											<button type="button" class="rounded border border-[#e5574f]/50 px-2 py-0.5 font-sans text-[12px] text-[#f3a39d] hover:bg-[#e5574f]/10 disabled:opacity-45" disabled={busy || (mode === 'live' && !!row.session.account_network && row.session.account_network !== network)} on:click|stopPropagation={() => dispatch('close', row.session.id)}>Close</button>
										{/if}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{/if}
		{:else if tab === 'orders'}
			{#if orders.length === 0}
				<div class="grid gap-1 px-4 py-7 text-center text-[12.5px] text-sc-ink3">
					<b class="font-medium text-sc-ink2">{mode === 'live' ? 'No confirmed levels to show' : 'No levels watched'}</b>
					{mode === 'live' ? 'Check open orders at the venue. This view only shows locally recorded stops and targets.' : 'Paper stops and targets are watched on the live mark and show here.'}
				</div>
			{:else}
				<div class="table-wrap max-h-[460px] overflow-auto">
					<table class="w-full border-collapse tabular-nums">
						<thead><tr>
							<th>Market</th><th>Reduce only</th><th>Trigger</th><th>From mark</th><th class="details">Strategy</th><th></th>
						</tr></thead>
						<tbody>
							{#each orders as order, index (`${order.row.session.id}-${order.leg.id}-${index}`)}
								{@const asset = legAsset(order.leg, order.row.asset)}
								<tr class:current={order.row.session.id === selectedSessionId} on:click={() => dispatch('select', order.row.session.id)}>
									<td>
										<button class="market" type="button" aria-label={`Show ${asset} · ${order.row.sid}`}>
											<DeskCoin {asset} size={25} />
											<span>{asset}<small>{order.row.sid}</small></span>
										</button>
									</td>
									<td>{order.type}<small>{order.leg.side === 'long' ? 'Sell' : 'Buy'} {fmtQty(order.leg.size)}</small></td>
									<td>{fmtPx(order.trigger)}</td>
									<td>{fmtPct(order.dist, 2)}</td>
									<td class="details"><div title={order.row.name}>{order.row.name}</div></td>
									<td><DeskIcon name="right" size={14} /></td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{/if}
			{#if orders.length}
				<p class="border-t border-sc-line py-3 text-xs text-sc-ink3">{mode === 'live' ? 'Recorded levels · verify open orders at the venue.' : 'Paper exits fill at the level when the live mark touches it.'}</p>
			{/if}
		{:else if tab === 'fills'}
			{#if historyNote}<p class="px-3 py-1.5 text-[12px] text-amber-300">{historyNote}</p>{/if}
			{#if !historyNote || scopedFills.length}
				<DeskFillsTable {mode} fills={scopedFills} {selectedSid} />
			{/if}
		{:else if tab === 'decisions'}
			{#if journalNote}
				<p class="px-3 py-2 text-xs text-amber-300" role="status">{journalNote}
					{#if canRetryJournal}<button type="button" class="underline" on:click={() => dispatch('retryJournal')}>Retry</button>{/if}
				</p>
			{/if}
			{#if !journalNote || scopedJournal.length}
				<DeskJournalList {mode} events={scopedJournal} windowDays={journalDays} complete={!journalNote} />
			{/if}
		{:else if tab === 'performance'}
			<DeskPerformance {mode} rows={scopedRows} fills={scopedFills} {equity} {selectedSid} scoped={scope === 'strategy'} {scopeLabel} {historyNote} {now} />
		{:else}
			<DeskRiskPanel {mode} {readOnly} {fleet} {risk} rows={scopedRows} />
		{/if}
	</div>
</section>

<style>
	section {padding:0 var(--pad);container:book / inline-size}
	.scope {display:flex;justify-content:space-between;align-items:center;padding:10px 0;gap:7px;flex-wrap:wrap;border-bottom:1px solid var(--line)}
	.scope span {font-size:13px;color:var(--muted);overflow-wrap:anywhere}
	.scope button {border-radius:5px;padding:4px 10px}
	.scope button[aria-pressed=true] {background:#20314a;color:#e4edfc}
	.populated {min-height:180px}
	.table-wrap{container-type:inline-size}
	table{font-size:13px;white-space:nowrap;text-align:right}
	th,td{padding:10px 7px}
	th{position:sticky;top:0;background:var(--bg-secondary);font-size:12px;font-weight:400;color:var(--muted);height:42px}
	td:first-child,th:first-child,.strategy{text-align:left}
	td div{max-width:clamp(100px,17cqw,220px);overflow:hidden;text-overflow:ellipsis}
	tbody tr{border-top:1px solid #ffffff12;cursor:pointer}
	tbody tr:hover{background:#ffffff06}
	.current{background:var(--desk-selected);box-shadow:inset 2px 0 var(--desk-accent)}
	.market{display:flex;align-items:center;gap:8px;text-align:left;font-weight:600}
	.long{color:var(--gain)}
	.short{color:var(--loss)}
	small{display:block;margin-top:3px;color:var(--muted);font-weight:400;font-size:11px}
	.compact-id{display:none}
	@container (max-width:850px){
		.strategy{display:none}
		.compact-id{display:block}
		table,th{font-size:11.5px}
		th,td{padding-inline:5px}
	}
	@container (max-width:640px){.details{display:none}}
	@container (max-width:420px){
		.market :global(svg){display:none}
		th,td{padding-inline:3px}
		table,th,td button{font-size:11px}
	}
	.book-head,.tabs,.tabs button,.tools,.filter,.more {display:flex;align-items:center}
	.book-head {justify-content:space-between;gap:0 8px;border-bottom:1px solid var(--line);flex-wrap:wrap}
	.tabs {flex-wrap:wrap;gap:0 clamp(14px,2.1cqw,24px)}
	.tabs button {min-height:52px;font-weight:600;color:var(--muted);gap:6px;border-bottom:2px solid transparent;margin-bottom:-1px}
	.tabs button[aria-selected=true]{color:var(--text-primary);border-color:var(--desk-accent)}
	.tabs span {background:#ffffff0f;border-radius:5px;padding:1px 5px;font-size:11px}
	.tabs [aria-selected=true] span {background:var(--desk-selected);color:var(--desk-accent)}
	.tools {gap:14px}
	.tools button {color:var(--muted);min-height:40px;gap:5px;justify-content:center;font-size:12px;font-weight:600}
	.tools button[aria-expanded=true],.tools button:hover,.tabs button:hover{color:var(--desk-accent)}
	.more {display:none}
	.more[aria-expanded=true] :global(svg) {transform:rotate(180deg)}
	@container book (max-width:810px) {.tabs{font-size:13px;gap:0 12px}}
	@container book (max-width:680px) {
		.more {display:flex}
		.tabs:not(.expanded) .secondary[aria-selected=false] {display:none}
	}
	@container (max-width:600px){section{padding:0 10px}.tabs{gap:0 12px;font-size:12px}.tabs button{min-height:42px}}
	@container book (max-width:460px){
		.tabs span{display:none}
		.tabs{gap:0 10px}
		.tools{width:100%;justify-content:space-between}
	}
</style>
