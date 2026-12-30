<script lang="ts">
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	/**
	 * Dedicated daily P&L calendar page: realized P&L per UTC calendar day,
	 * weekly rollups, month summary stats, mode/asset/strategy/side filtering,
	 * and a per-day closed-trade drill-down.
	 */
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { calendarScope, type CalendarScope } from '$lib/utils/monitoringScope';
	import { getForvenDailyPnl, getForvenDailyPnlTrades } from '$lib/api';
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

	async function loadMonth(): Promise<void> {
		const seq = ++loadSeq;
		loading = true;
		error = '';
		try {
			const res = await getForvenDailyPnl({ month, ...activeFilters() });
			if (seq !== loadSeq) return;
			calendarData = res;
			if (selectedDate && !res.days.some((d) => d.date === selectedDate)) {
				selectedDate = null;
				dayTrades = [];
				dayTradesTotal = 0;
			}
		} catch (e) {
			if (seq === loadSeq) {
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
			dayTrades = res.trades;
			dayTradesTotal = res.total;
		} catch (e) {
			if (seq === daySeq) {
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
		daySeq++;
		selectedDate = null;
		dayTrades = [];
		calendarData = null;
		void loadMonth();
	}

	function clearFilters(): void {
		asset = '';
		strategy = '';
		direction = '';
		applyFilters();
	}

	function onMonthChange(event: CustomEvent<string>): void {
		month = event.detail;
		applyFilters();
	}

	function onSelectDay(event: CustomEvent<string | null>): void {
		const next = event.detail;
		selectedDate = next;
		if (!next) {
			dayTrades = [];
			dayTradesTotal = 0;
			dayError = '';
			return;
		}
		void loadDayTrades(next);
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
		const live = String(trade.execution_type ?? '').toLowerCase() === 'live';
		return `${live ? '/live-trades' : '/paper-trades'}?select=${encodeURIComponent(sid)}`;
	}

	function notional(trade: ForvenDailyPnlTrade): number | null {
		if (trade.size === null || trade.entry_price === null) return null;
		return Math.abs(trade.size * trade.entry_price);
	}

	let mounted = false;
	onMount(() => { mounted = true; });

	// Navigating between scope links can reuse this route component.
	$: if (mounted) readCalendarUrl($page.url);
	function readCalendarUrl(url: URL): void {
		mode = calendarScope(url);
		const selectedMonth = url.searchParams.get('month')?.trim() ?? '';
		month = /^\d{4}-(0[1-9]|1[0-2])$/.test(selectedMonth) ? selectedMonth : monthKeyUtc();
		applyFilters();
	}

	const th = 'whitespace-nowrap border-b border-sc-line bg-sc-panel2/60 px-2.5 py-2 font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3';
	const td = 'whitespace-nowrap border-b border-sc-line px-2.5 py-1.5 text-xs';
</script>

<div class="flex h-full min-h-0 flex-col overflow-hidden bg-sc-bg">
	<!-- Header -->
	<div class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line bg-sc-panel px-4 py-3 sm:px-6">
		<div class="flex flex-col items-baseline gap-0 sm:flex-row sm:gap-3">
			<h1 class="text-[22px] font-semibold tracking-tight text-sc-ink">PnL Calendar</h1>
			<span class="text-xs text-sc-ink3 sm:text-sm">{subtitle}</span>
		</div>
		<div class="flex items-center gap-2">
			<a href="/all-trades" class="terminal-button text-[12px]">All trades →</a>
			<button type="button" class="terminal-button text-[12px]" on:click={refresh} disabled={loading}>
				{loading ? 'Loading…' : 'Refresh'}
			</button>
		</div>
	</div>

	<!-- Body -->
	<div class="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-6 sm:py-5">
		<div class="mx-auto grid max-w-[1200px] gap-4">
			<!-- Filters -->
			<div class="flex flex-wrap items-center gap-2">
				<div class="inline-flex overflow-hidden rounded-md border border-sc-line2 bg-sc-panel" role="group" aria-label="Execution mode">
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

				<span class="ml-auto hidden text-[11.5px] text-sc-ink3 lg:inline">
					Click a highlighted day to inspect closed trades.
				</span>
			</div>

			<!-- Calendar -->
			<PnlCalendar
				{month}
				data={calendarData}
				{loading}
				{error}
				{selectedDate}
				{todayKey}
				subtitle="Grouped by UTC close date"
				on:monthChange={onMonthChange}
				on:selectDay={onSelectDay}
			/>

			<!-- Day drill-down -->
			{#if selectedDate}
				<section class="overflow-hidden rounded-md border border-sc-line bg-sc-panel" aria-label={`Closed trades on ${selectedDate}`} data-testid="pnl-calendar-day-detail">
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
							on:click={() => { selectedDate = null; dayTrades = []; }}
						>
							Close
						</button>
					</div>

					{#if dayLoading}
						<p class="px-4 py-5 text-center text-xs text-sc-ink3" role="status">Loading trades…</p>
					{:else if dayError}
						<p class="px-4 py-4 text-xs text-red-400" role="alert">{dayError}</p>
					{:else if dayTrades.length === 0}
						<p class="px-4 py-5 text-center text-xs text-sc-ink3">No closed trades recorded on this UTC date.</p>
					{:else}
						<div class="overflow-x-auto">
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
											<td class={`${td} text-sc-ink2`}>{fmtUtcTime(trade.closed_at)}</td>
											<td class={`${td} font-sans`}>
												{#if trade.strategy_id || trade.strategy}
													<a href={tradeHref(trade)} class="text-sc-accent hover:underline">
														{trade.strategy_id ?? trade.strategy}
													</a>
												{:else}
													<span class="text-sc-ink3">—</span>
												{/if}
											</td>
											<td class={`${td} font-sans text-sc-ink`}>{trade.asset ?? '—'}</td>
											<td class={`${td} font-sans`}>
												<span class={`rounded-full border px-2 py-0.5 text-[11px] ${side === 'long' ? 'border-emerald-500/40 text-emerald-400' : 'border-red-500/40 text-red-400'}`}>
													{cap1(side || '—')}
												</span>
											</td>
											<td class={`${td} font-sans text-sc-ink2`}>{execLabel(trade.execution_type)}</td>
											<td class={`${td} text-right text-sc-ink2`}>
												{fmtPx(trade.entry_price)} → {fmtPx(trade.exit_price)}
											</td>
											<td class={`${td} text-right text-sc-ink2`}>{fmtUsd(notional(trade), { digits: 0 })}</td>
											<td class={`${td} text-right font-medium ${pnlTextClass(trade.gross_pnl_usd)}`}>
												{fmtUsd(trade.gross_pnl_usd, { signed: true })}
											</td>
											<td class={`${td} text-right text-sc-ink2`}>{fmtUsd(trade.fees_usd, { digits: 4 })}</td>
											<td class={`${td} text-right text-sc-ink2`}>{fmtUsd(trade.funding_usd, { digits: 4 })}</td>
											<td class={`${td} text-right font-medium ${pnlTextClass(measuredNet(trade))}`}>
												{measuredNet(trade) === null ? 'Unavailable' : fmtUsd(measuredNet(trade), { signed: true })}
											</td>
											<td class={`${td} max-w-[14rem] truncate font-sans text-sc-ink3`} title={trade.close_reason ?? ''}>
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
	</div>
</div>
