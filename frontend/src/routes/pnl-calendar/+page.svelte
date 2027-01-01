<script lang="ts">
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	/**
	 * Dedicated daily P&L calendar page: realized P&L per UTC calendar day,
	 * weekly rollups, month summary stats, mode/asset/strategy/side filtering,
	 * and a per-day closed-trade drill-down.
	 */
	import { onDestroy, onMount, tick } from 'svelte';
	import DeskIcon from '$lib/components/trading/desk/DeskIcon.svelte';
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { calendarScope, type CalendarScope } from '$lib/utils/monitoringScope';
	import { getForvenDailyPnl, getForvenDailyPnlTrades } from '$lib/api';
	import { ApiError } from '$lib/api/core';
	import type {
		ForvenDailyPnlResponse,
		ForvenDailyPnlTrade,
	} from '$lib/api';
	import PnlCalendar from '$lib/components/trading/PnlCalendar.svelte';
	import {
		dateKeyUtc,
		calendarAmount,
		formatCalendarUsd,
		formatDayLabel,
		monthKeyUtc,
		pnlTextClass,
	} from '$lib/utils/pnlCalendar';
	import { cap1, fmtPx, fmtUsd, parseTs } from '$lib/utils/tradingDesk/format';

	const MODES: Array<{ key: CalendarScope; label: string }> = [
		{ key: 'paper', label: 'Paper' },
		{ key: 'live', label: 'Live' },
		{ key: 'all', label: 'All' },
	];

	const todayKey = dateKeyUtc();
	let month = monthKeyUtc();
	let mode: CalendarScope = calendarScope($page.url);
	let asset = '';
	let strategy = '';
	let direction = '';

	let calendarData: ForvenDailyPnlResponse | null = null;
	let loading = false;
	let error = '';
	let loadSeq = 0;

	let selectedDate: string | null = null;
	let dayTrades: ForvenDailyPnlTrade[] = [];
	let dayTradesTotal = 0;
	let dayLoading = false;
	let dayError = '';
	let daySeq = 0;
	let detail: HTMLElement | undefined;

	$: hasExtraFilters = !!(asset.trim() || strategy.trim() || direction);
	$: selectedEntry = selectedDate
		? calendarData?.days.find((d) => d.date === selectedDate) ?? null
		: null;
	$: subtitle =
		mode === 'live'
			? 'Live closed trades · UTC'
			: mode === 'paper'
				? 'Simulated paper trades · UTC'
				: 'Paper and live combined · UTC';

	function activeFilters() {
		return {
			execution_type: mode === 'all' ? undefined : mode,
			asset: asset.trim().toUpperCase() || undefined,
			strategy: strategy.trim() || undefined,
			direction: direction || undefined,
		};
	}

	function clearDeniedCalendar(cause: unknown): boolean {
		if (!(cause instanceof ApiError) || ![401, 403].includes(cause.status)) return false;
		// Both reads share permissions. An older success from either must not restore data.
		loadSeq++;
		calendarData = null;
		loading = false;
		error = cause.message;
		clearSelectedDay();
		return true;
	}

	async function loadMonth(): Promise<void> {
		const seq = ++loadSeq;
		const requestedMonth = month;
		loading = true;
		error = '';
		try {
			const res = await getForvenDailyPnl({ month: requestedMonth, ...activeFilters() });
			if (seq !== loadSeq) return;
			if (res.month !== requestedMonth) throw new Error('The requested month could not be verified.');
			calendarData = res;
			if (selectedDate && !res.days.some((d) => d.date === selectedDate)) clearSelectedDay();
		} catch (e) {
			if (seq === loadSeq && !clearDeniedCalendar(e)) {
				error = e instanceof Error ? e.message : 'Failed to load daily P&L';
			}
		} finally {
			if (seq === loadSeq) loading = false;
		}
	}

	async function loadDayTrades(date: string): Promise<void> {
		const seq = ++daySeq;
		dayLoading = true;
		dayError = '';
		try {
			const res = await getForvenDailyPnlTrades(date, { ...activeFilters(), limit: 200 });
			if (seq !== daySeq) return;
			if (res.date !== date) throw new Error('The requested day could not be verified.');
			dayTrades = res.trades;
			dayTradesTotal = res.total;
		} catch (e) {
			if (seq === daySeq && !clearDeniedCalendar(e)) {
				dayError = e instanceof Error ? e.message : 'Failed to load trades for this day';
				dayTrades = [];
				dayTradesTotal = 0;
			}
		} finally {
			if (seq === daySeq) dayLoading = false;
		}
	}

	function setMode(next: CalendarScope): void {
		if (mode === next) return;
		const url = new URL($page.url);
		url.searchParams.delete('mode');
		url.searchParams.set('scope', next);
		url.searchParams.set('month', month);
		void goto(url, { replaceState: true, keepFocus: true, noScroll: true });
	}

	function applyFilters(): void {
		clearSelectedDay();
		calendarData = null;
		void loadMonth();
	}

	function clearSelectedDay(): void {
		daySeq++;
		selectedDate = null;
		dayTrades = [];
		dayTradesTotal = 0;
		dayLoading = false;
		dayError = '';
	}

	function clearFilters(): void {
		asset = '';
		strategy = '';
		direction = '';
		applyFilters();
	}

	function onMonthChange(event: CustomEvent<string>): void {
		const url = new URL($page.url);
		url.searchParams.set('month', event.detail);
		void goto(url, { replaceState: true, keepFocus: true, noScroll: true });
	}

	function onSelectDay(event: CustomEvent<string | null>): void {
		const next = event.detail;
		clearSelectedDay();
		if (!next) return;
		selectedDate = next;
		void loadDayTrades(next);
		void tick().then(() => {
			if (selectedDate === next) detail?.scrollIntoView?.({ block: 'nearest' });
		});
	}

	function refresh(): void {
		void loadMonth();
		if (selectedDate) void loadDayTrades(selectedDate);
	}

	function fmtUtcTime(value: string | null | undefined): string {
		const ms = parseTs(value);
		if (ms === null) return '—';
		const d = new Date(ms);
		return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}:${String(d.getUTCSeconds()).padStart(2, '0')}`;
	}

	function execLabel(value: string | null | undefined): string {
		const v = String(value ?? '').toLowerCase();
		if (v === 'live') return 'Live';
		if (v === 'paper' || v === 'paper_challenger') return 'Paper';
		return value ? String(value) : '—';
	}

	function tradeHref(trade: ForvenDailyPnlTrade): string {
		const sid = String(trade.strategy_id ?? trade.strategy ?? '').trim();
		if (sid.startsWith('bot:')) return '/bot-factory';
		const live = String(trade.execution_type ?? '').toLowerCase() === 'live';
		return `${live ? '/live-trades' : '/paper-trades'}?select=${encodeURIComponent(sid)}`;
	}

	function notional(trade: ForvenDailyPnlTrade): number | null {
		if (trade.size === null || trade.entry_price === null) return null;
		return Math.abs(trade.size * trade.entry_price);
	}

	let mounted = false;
	onMount(() => { mounted = true; });
	onDestroy(() => { loadSeq++; daySeq++; });

	// Navigating between scope links can reuse this route component.
	$: if (mounted) readCalendarUrl($page.url);
	function readCalendarUrl(url: URL): void {
		mode = calendarScope(url);
		const selectedMonth = url.searchParams.get('month')?.trim() ?? '';
		month = /^\d{4}-(0[1-9]|1[0-2])$/.test(selectedMonth) && !selectedMonth.startsWith('0000') ? selectedMonth : monthKeyUtc();
		applyFilters();
	}

	const th = 'whitespace-nowrap border-b border-sc-line bg-sc-panel2/60 px-2.5 py-2.5 text-[12px] font-medium text-sc-ink3';
	const td = 'whitespace-nowrap border-b border-sc-line px-2.5 py-2.5 text-[13px]';
</script>

<svelte:head><title>PnL Calendar | Forven</title></svelte:head>

<div class="calendar-page" data-testid="pnl-calendar-page">
	<header class="heading">
		<div class="title">
			<h1>PnL Calendar</h1>
			<span>{subtitle}</span>
		</div>
		<div class="actions">
			<button type="button" on:click={refresh} disabled={loading} title="Refresh" aria-label={loading ? 'Loading…' : 'Refresh'}><DeskIcon name="reset" /></button>
			<a href="/all-trades">All trades →</a>
		</div>
	</header>

	<div class="filters">
		<div class="modes" role="group" aria-label="Execution mode">
			{#each MODES as item (item.key)}
				<button
					type="button"
					aria-pressed={mode === item.key}
					class={`px-3 py-1.5 text-xs font-medium transition-colors ${
						mode === item.key
							? 'bg-sc-accent/15 text-sc-accent'
							: 'text-sc-ink3 hover:text-sc-ink'
					}`}
					on:click={() => setMode(item.key)}
				>
					{item.label}
				</button>
			{/each}
		</div>

		<input
			type="text"
			class="terminal-input w-24 py-1 text-xs"
			placeholder="Asset"
			aria-label="Filter by asset"
			bind:value={asset}
			on:change={applyFilters}
		/>
		<input
			type="text"
			class="terminal-input w-36 py-1 text-xs"
			placeholder="Strategy"
			aria-label="Filter by strategy"
			bind:value={strategy}
			on:change={applyFilters}
		/>
		<select
			class="terminal-select w-auto py-1 text-xs"
			aria-label="Filter by side"
			bind:value={direction}
			on:change={applyFilters}
		>
			<option value="">Any side</option>
			<option value="long">Long</option>
			<option value="short">Short</option>
		</select>
		{#if hasExtraFilters}
			<button type="button" class="terminal-button py-1 text-xs" on:click={clearFilters}>
				Clear
			</button>
		{/if}

		<span class="hint">Select a trading day to inspect its closes.</span>
	</div>

	<!-- Calendar -->
	<PnlCalendar
		{month}
		data={calendarData}
		{loading}
		{error}
		{selectedDate}
		{todayKey}
		subtitle=""
		on:monthChange={onMonthChange}
		on:selectDay={onSelectDay}
	/>

	<!-- Day drill-down -->
	{#if selectedDate}
		<section bind:this={detail} class="detail" aria-label={`Closed trades on ${selectedDate}`} data-testid="pnl-calendar-day-detail">
			<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line px-4 py-2.5">
				<div class="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
					<h3 class="text-sm font-semibold text-sc-ink">{formatDayLabel(selectedDate)}</h3>
					{#if selectedEntry}
						{@const net = calendarAmount(selectedEntry, 'net')}
						<span class={`font-plex-mono text-sm font-semibold tabular-nums ${pnlTextClass(selectedEntry.gross_pnl)}`}>
							Gross {formatCalendarUsd(selectedEntry.gross_pnl)}
						</span>
						<span class={`font-plex-mono text-sm font-semibold tabular-nums ${pnlTextClass(net)}`}>
							Net {formatCalendarUsd(net)}
						</span>
						<span class="text-xs text-sc-ink3">
							{coverageNote(selectedEntry) || `${selectedEntry.trades} closed · ${selectedEntry.wins}W / ${selectedEntry.losses}L net`}
						</span>
					{/if}
				</div>
				<button
					type="button"
					class="text-xs text-sc-ink3 hover:text-sc-ink"
					on:click={clearSelectedDay}
				>
					Close
				</button>
			</div>

			{#if dayLoading}
				<p class="px-4 py-5 text-center text-xs text-sc-ink3" role="status">Loading trades…</p>
			{:else if dayError}
				<p class="px-4 py-4 text-xs text-red-400" role="alert">{dayError}
					<button type="button" class="underline" on:click={() => selectedDate && void loadDayTrades(selectedDate)}>Retry day</button>
				</p>
			{:else if dayTrades.length === 0}
				<p class="px-4 py-5 text-center text-xs text-sc-ink3">No closed trades recorded on this UTC date.</p>
			{:else}
				<div class="trade-scroll">
					<table class="w-full border-collapse">
						<thead>
							<tr>
								<th class={`${th} text-left`}>Closed (UTC)</th>
								<th class={`${th} text-left`}>Strategy</th>
								<th class={`${th} text-left`}>Asset</th>
								<th class={`${th} text-left`}>Side</th>
								<th class={`${th} text-left`}>Mode</th>
								<th class={`${th} text-right`}>Entry → Exit</th>
								<th class={`${th} text-right`}>Notional</th>
								<th class={`${th} text-right`}>Gross P&amp;L</th>
								<th class={`${th} text-right`} title="Negative fees are rebates">Fees</th>
								<th class={`${th} text-right`} title="Negative funding costs are credits">Funding cost</th>
								<th class={`${th} text-right`}>Net P&amp;L</th>
								<th class={`${th} text-left`}>Close reason</th>
							</tr>
						</thead>
						<tbody class="font-plex-mono tabular-nums">
							{#each dayTrades as trade (trade.id)}
								{@const side = String(trade.direction ?? '').toLowerCase()}
								<tr class="hover:bg-sc-hover">
									<td data-label="Closed (UTC)" class={`${td} text-sc-ink2`}>{fmtUtcTime(trade.closed_at)}</td>
									<td data-label="Strategy" class={`${td} font-sans`}>
										{#if trade.strategy_id || trade.strategy}
											<a href={tradeHref(trade)} class="text-sc-accent hover:underline">
												{trade.strategy_id ?? trade.strategy}
											</a>
										{:else}
											<span class="text-sc-ink3">—</span>
										{/if}
									</td>
									<td data-label="Asset" class={`${td} font-sans text-sc-ink`}>{trade.asset ?? '—'}</td>
									<td data-label="Side" class={`${td} font-sans`}>
										<span class={`rounded-full border px-2 py-0.5 text-[11px] ${side === 'long' ? 'border-emerald-500/40 text-emerald-400' : 'border-red-500/40 text-red-400'}`}>
											{cap1(side || '—')}
										</span>
									</td>
									<td data-label="Mode" class={`${td} font-sans text-sc-ink2`}>{execLabel(trade.execution_type)}</td>
									<td data-label="Entry → Exit" class={`${td} text-right text-sc-ink2`}>
										{fmtPx(trade.entry_price)} → {fmtPx(trade.exit_price)}
									</td>
									<td data-label="Notional" class={`${td} text-right text-sc-ink2`}>{fmtUsd(notional(trade), { digits: 0 })}</td>
									<td data-label="Gross P&L" class={`${td} text-right font-medium ${pnlTextClass(trade.gross_pnl_usd)}`}>
										{fmtUsd(trade.gross_pnl_usd, { signed: true })}
									</td>
									<td data-label="Fees" class={`${td} text-right text-sc-ink2`}>{fmtUsd(trade.fees_usd, { digits: 4 })}</td>
									<td data-label="Funding cost" class={`${td} text-right text-sc-ink2`}>{fmtUsd(trade.funding_usd, { digits: 4 })}</td>
									<td data-label="Net P&L" class={`${td} text-right font-medium ${pnlTextClass(measuredNet(trade))}`}>
										{measuredNet(trade) === null ? 'Unavailable' : fmtUsd(measuredNet(trade), { signed: true })}
									</td>
									<td data-label="Close reason" class={`${td} max-w-[14rem] truncate font-sans text-sc-ink3`} title={trade.close_reason ?? ''}>
										{trade.close_reason ?? '—'}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
				{#if dayTradesTotal > dayTrades.length}
					<p class="border-t border-sc-line px-4 py-2 text-[11px] text-sc-ink3">
						Showing {dayTrades.length} of {dayTradesTotal} closed trades for this day.
					</p>
				{/if}
			{/if}
		</section>
	{/if}
</div>

<style>
	.calendar-page {
		container: calendar-page / inline-size; margin:0 auto; max-width:1440px;
		display:grid; grid-template-columns:minmax(0,1fr); gap:16px;
		padding:clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 36px;
		font-size:14px; color:#e4edfc; font-variant-numeric:tabular-nums; overflow-wrap:anywhere;
	}
	.heading,.title,.actions,.actions > *,.filters,.modes { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
	.heading { justify-content:space-between; gap:12px; }
	.title { gap:4px 12px; }
	h1 { font-size:24px; font-weight:600; line-height:1.3; letter-spacing:-.65px; }
	.title span,.hint { font-size:12px; color:#a4b5cc; }
	.actions > *,.filters > input,.filters > select,.filters > button,.modes {
		min-height:36px; padding:7px 11px; border-radius:8px; border:1px solid #2b3b52; color:#c1d3ec; background:#111a28;
		font-size:13px; min-width:0;
	}
	.actions > *:hover,.filters > button:hover { background:#20314a; color:white; }
	.filters,.detail { border:1px solid #253146; border-radius:14px; background:#101824; padding:14px 16px; }
	.filters > input,.filters > select,.modes { background:#0b121d; color:#dce9fc; }
	.filters > input { width:clamp(110px,14cqi,200px); }
	.modes { padding:3px; gap:3px; }
	.modes button { font-size:13px; font-weight:500; padding:5px 12px; border-radius:6px; }
	.modes button[aria-pressed=true] { color:#e4edfc; background:#20314a; }
	.hint { margin-left:auto; }
	.detail { overflow:hidden; padding:0; }
	.detail h3 { font-size:16px; }
	.detail button { color:#8dbfff; padding:6px; font-size:13px; }
	.trade-scroll { max-height:45dvh; overflow:auto; }
	thead { position:sticky; top:0; z-index:1; background:#0d1521; }
	@container calendar-page (max-width:980px) {
		.hint {display:none}
		thead {display:none}
		table,tbody {display:block}
		tr {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;padding:14px;border-bottom:1px solid #253146}
		tr td {padding:0;white-space:normal;text-align:left;border-bottom:0;overflow-wrap:anywhere;max-width:100%}
		td::before {content:attr(data-label);display:block;color:#a4b5cc;font-size:12px;margin-bottom:5px;font-family:var(--font-sans,sans-serif)}
	}
	@container calendar-page (max-width:680px) {
		h1 {font-size:21px}
		.filters {padding:12px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}
		.modes {grid-column:1/-1}
		.modes button {flex:1}
		.filters > input {width:100%}
		tr {grid-template-columns:repeat(2,minmax(0,1fr))}
	}
</style>
