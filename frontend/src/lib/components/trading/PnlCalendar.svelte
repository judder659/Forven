<script lang="ts">
	import { coverageNote, hasMissingNet } from '$lib/utils/netMeasurement';
	/**
	 * Monthly calendar grid showing realized net or gross P&L per UTC day with heat-tinted
	 * cells, optional weekly totals, month summary strip, and day selection.
	 */
	import { createEventDispatcher } from 'svelte';
	import type { ForvenDailyPnlResponse } from '$lib/api';
	import {
		WEEKDAYS,
		buildCalendarWeeks,
		calendarAmount,
		calendarDayStats,
		defaultCalendarBasis,
		dateKeyUtc,
		formatCalendarUsd,
		formatDayLabel,
		formatMonthLabel,
		formatShortDate,
		heatStyle,
		monthKeyUtc,
		pnlTextClass,
		shiftMonth,
		type CalendarBasis,
		type CalendarPalette,
	} from '$lib/utils/pnlCalendar';

	export let month: string = monthKeyUtc();
	export let data: ForvenDailyPnlResponse | null = null;
	export let loading = false;
	export let error = '';
	export let selectedDate: string | null = null;
	export let todayKey: string = dateKeyUtc();
	export let compact = false;
	export let showSummary = true;
	export let showWeeks = true;
	export let selectable = true;
	export let palette: CalendarPalette = 'emerald';
	export let subtitle = '';

	const dispatch = createEventDispatcher<{
		monthChange: string;
		selectDay: string | null;
	}>();

	let dayList = false;
	let preference: CalendarBasis | null = null;
	const bases = ['net', 'gross'] as const;
	$: basis = preference ?? defaultCalendarBasis(data);
	$: gross = basis === 'gross';
	$: basisLabel = gross ? 'Gross' : 'Net';
	$: currentMonthKey = todayKey.slice(0, 7);
	$: isCurrentMonth = month === currentMonthKey;
	$: days = data?.days ?? [];
	$: summary = data?.summary ?? null;
	$: monthAmount = summary ? calendarAmount(summary, basis) : null;
	$: stats = data ? calendarDayStats(data, basis) : null;
	$: weeks = buildCalendarWeeks(month, days, todayKey);
	$: decidedDays = stats ? stats.green + stats.red : 0;
	$: dayWinPct = decidedDays > 0 && stats ? (stats.green / decidedDays) * 100 : null;
	$: decidedTrades = summary ? summary.wins + summary.losses : 0;
	$: tradeWinPct = decidedTrades > 0 && summary && !hasMissingNet(summary) ? (summary.wins / decidedTrades) * 100 : null;

	function go(delta: number): void {
		dispatch('monthChange', shiftMonth(month, delta));
	}

	function goToday(): void {
		if (!isCurrentMonth) dispatch('monthChange', currentMonthKey);
	}

	function toggleDay(date: string, hasEntry: boolean): void {
		if (!selectable || !hasEntry) return;
		dispatch('selectDay', selectedDate === date ? null : date);
	}
</script>

<div class="grid min-w-0 gap-3" class:full={!compact} data-testid="pnl-calendar">
	<!-- Toolbar -->
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div class="month-nav flex items-center gap-1.5">
			<button
				type="button"
				class="terminal-button-icon h-7 w-7 border border-sc-line2 bg-sc-panel2"
				aria-label="Previous month"
				on:click={() => go(-1)}
			>
				<svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6" /></svg>
			</button>
			<h2 class={compact ? 'min-w-[8.5rem] text-center text-[13px] font-semibold text-sc-ink' : 'min-w-[10.5rem] text-center text-[16px] font-semibold text-sc-ink'}>
				{formatMonthLabel(month)}
			</h2>
			<button
				type="button"
				class="terminal-button-icon h-7 w-7 border border-sc-line2 bg-sc-panel2"
				aria-label="Next month"
				on:click={() => go(1)}
			>
				<svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6" /></svg>
			</button>
			{#if !isCurrentMonth}
				<button
					type="button"
					class="ml-1 rounded-md border border-sc-line2 bg-sc-panel2 px-2 py-1 text-[11.5px] font-medium text-sc-ink2 hover:border-sc-ink4 hover:text-sc-ink"
					on:click={goToday}
				>
					Today
				</button>
			{/if}
		</div>

		<div class="flex flex-wrap items-center gap-2 text-[11.5px] text-sc-ink3">
			{#if !compact}
				<div class="views" role="group" aria-label="Calendar view">
					<button type="button" aria-pressed={!dayList} on:click={() => dayList = false}>Calendar</button>
					<button type="button" aria-pressed={dayList} on:click={() => dayList = true}>Daily list</button>
				</div>
			{/if}
			<div class="inline-flex overflow-hidden rounded-md border border-sc-line2 bg-sc-panel" role="group" aria-label="P&L basis">
				{#each bases as option}
					<button
						type="button"
						aria-pressed={basis === option}
						class={`px-2.5 py-1 font-medium ${basis === option ? 'bg-sc-accent/15 text-sc-accent' : 'hover:text-sc-ink'}`}
						on:click={() => preference = option}
					>{option === 'gross' ? 'Gross' : 'Net'}</button>
				{/each}
			</div>
			<span>{gross ? 'Before fees & funding' : 'After fees & funding'}</span>
			{#if loading}
				<span role="status">Loading…</span>
			{/if}
			{#if compact && summary}
				<span class={`font-plex-mono font-medium tabular-nums ${pnlTextClass(monthAmount, palette)}`}>
					{formatCalendarUsd(monthAmount, true)}
				</span>
				<span class="text-sc-ink4">·</span>
				<span>{summary.trading_days}d</span>
			{:else if subtitle}
				<span>{subtitle}</span>
			{/if}
		</div>
	</div>

	{#if summary && hasMissingNet(summary)}
		<div class="text-xs text-amber-300" data-testid="pnl-coverage">
			{#if gross}Showing gross P&amp;L. {/if}
			{#if summary.measured_count != null}
				{summary.measured_count} of {summary.trades} closes measured after fees and funding.
			{:else}
				Net P&amp;L unavailable.
			{/if}
			{#if summary.measured_net_pnl_usd != null}
				Measured net subtotal {formatCalendarUsd(summary.measured_net_pnl_usd)}.
			{/if}
			{#if !gross}Day rankings use complete days only.{/if}
		</div>
	{/if}

	<!-- Month summary strip -->
	{#if showSummary}
		<div class="summary grid grid-cols-2 gap-2 sm:grid-cols-4" data-testid="pnl-calendar-summary">
			<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2.5">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3">Monthly {basisLabel} P&amp;L</div>
				<div class={`mt-0.5 font-plex-mono text-[17px] font-semibold tabular-nums ${summary && summary.trades > 0 ? pnlTextClass(monthAmount, palette) : 'text-sc-ink3'}`}>
					{summary && summary.trades > 0 ? formatCalendarUsd(monthAmount) : '—'}
				</div>
				<div class="mt-0.5 text-[11px] text-sc-ink3">
					{#if !summary}
						{loading ? 'Loading month…' : 'Month summary unavailable'}
					{:else if summary.trades > 0}
						{#if gross}
							{hasMissingNet(summary) ? 'Net incomplete' : `Net ${formatCalendarUsd(summary.net_pnl)}`}
						{:else}
							Gross {formatCalendarUsd(summary.gross_pnl)}
						{/if}
					{:else}
						No closed trades
					{/if}
				</div>
			</div>

			<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2.5">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3">Green / Red Days</div>
				<div class="mt-0.5 font-plex-mono text-[17px] font-semibold tabular-nums text-sc-ink">
					{#if stats && stats.green + stats.red + stats.flat > 0}
						<span class={pnlTextClass(1, palette)}>{stats.green}W</span>
						<span class="mx-1 text-sc-ink4">/</span>
						<span class={pnlTextClass(-1, palette)}>{stats.red}L</span>
						{#if stats.flat > 0}
							<span class="ml-1 text-[13px] font-normal text-sc-ink3">· {stats.flat}F</span>
						{/if}
					{:else}
						<span class="text-sc-ink3">—</span>
					{/if}
				</div>
				<div class="mt-0.5 text-[11px] text-sc-ink3">
					{#if dayWinPct !== null}
						{dayWinPct.toFixed(0)}% positive ·
					{/if}
					{summary ? `${summary.trading_days} active days` : '—'}
				</div>
			</div>

			<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2.5">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3">Closed Trades</div>
				<div class="mt-0.5 font-plex-mono text-[17px] font-semibold tabular-nums text-sc-ink">
					{summary ? summary.trades : '—'}
				</div>
				<div class="mt-0.5 text-[11px] text-sc-ink3">
					{#if summary && gross && summary.trading_days}
						{(summary.trades / summary.trading_days).toFixed(1)} per active day
					{:else if summary && hasMissingNet(summary)}
						{summary.measured_count ?? 0} measured
					{:else if summary && tradeWinPct !== null}
						{summary.wins}W / {summary.losses}L · {tradeWinPct.toFixed(0)}% win
					{:else}
						—
					{/if}
				</div>
			</div>

			<div class="rounded-md border border-sc-line bg-sc-panel px-3 py-2.5">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3">Best / Worst Day</div>
				<div class="mt-0.5 flex flex-wrap items-baseline gap-x-1.5 font-plex-mono text-[15px] font-semibold tabular-nums">
					{#if stats?.best}
						<span class={pnlTextClass(stats.best.amount, palette)}>{formatCalendarUsd(stats.best.amount, true)}</span>
						<span class="text-sc-ink4">/</span>
						<span class={pnlTextClass(stats.worst?.amount ?? 0, palette)}>{stats.worst ? formatCalendarUsd(stats.worst.amount, true) : '—'}</span>
					{:else}
						<span class="text-[17px] text-sc-ink3">—</span>
					{/if}
				</div>
				<div class="mt-0.5 text-[11px] text-sc-ink3">
					{#if stats?.best && stats?.worst}
						{formatShortDate(stats.best.date)} · {formatShortDate(stats.worst.date)}
					{:else}
						—
					{/if}
				</div>
			</div>
		</div>
	{/if}

	{#if error}
		<div class="rounded-md border border-red-900 bg-red-500/10 px-3 py-2 text-xs text-red-300" role="alert">
			{error}
		</div>
	{/if}

	<!-- Calendar grid -->
	<div class="month rounded-md border border-sc-line bg-sc-panel {compact ? 'p-1.5' : 'p-2 sm:p-3'}">
		{#if dayList && !compact}
			<div class="day-list">
				{#each days as entry (entry.date)}
					{@const value = calendarAmount(entry, basis)}
					<button type="button" disabled={!selectable} aria-pressed={selectedDate === entry.date}
						on:click={() => toggleDay(entry.date, true)}>
						<span>{formatShortDate(entry.date)}</span>
						<span class="text-sc-ink3">{entry.trades} {entry.trades === 1 ? 'trade' : 'trades'}</span>
						<span class="range {pnlTextClass(value, palette)}" aria-hidden="true">
							{#if value !== null && stats && stats.maxAbs > 0}
								<i class:loss={value < 0} style:width={Math.min(50, Math.abs(value) / stats.maxAbs * 50) + '%'}></i>
							{/if}
						</span>
						<strong class={pnlTextClass(value, palette)}>
							{value === null ? (coverageNote(entry) || 'Unavailable') : formatCalendarUsd(value)}
						</strong>
					</button>
				{/each}
			</div>
		{:else}
			<div class={`grid grid-cols-7 ${showWeeks && !compact ? 'md:grid-cols-[repeat(7,minmax(0,1fr))_minmax(5.5rem,0.85fr)]' : ''} ${compact ? 'gap-1' : 'gap-1.5'}`}>
				{#each WEEKDAYS as dayName}
					<div class={`text-center font-plex-cond font-medium uppercase tracking-[0.06em] text-sc-ink3 ${compact ? 'pb-1 text-[10px]' : 'pb-1.5 text-[11px]'}`}>
						{dayName}
					</div>
				{/each}
				{#if showWeeks && !compact}
					<div class="hidden pb-1.5 text-center font-plex-cond text-[11px] font-medium uppercase tracking-[0.06em] text-sc-ink3 md:block">
						Week
					</div>
				{/if}

				{#each weeks as week (week.index)}
					{#each week.cells as cell (cell.date)}
						{@const entry = cell.entry}
						{@const isSelected = selectedDate === cell.date}
						{@const clickable = selectable && cell.inMonth && !!entry}
						{@const amount = entry ? calendarAmount(entry, basis) : null}
						{@const record = entry && !gross && !hasMissingNet(entry) ? `${entry.wins}W/${entry.losses}L` : ''}
						{@const detail = coverageNote(entry) || record}
						{@const label = entry
							? `${formatDayLabel(cell.date)}: ${basisLabel} ${formatCalendarUsd(amount)}, ${entry.trades} trade${entry.trades === 1 ? '' : 's'}${detail ? ` (${detail})` : ''}`
							: `${formatDayLabel(cell.date)}: no closed trades`}
						{#if !cell.inMonth}
							<div
								class={`rounded border border-transparent bg-sc-bg/35 ${compact ? 'min-h-[42px] p-1' : 'min-h-[68px] p-1.5 sm:min-h-[84px] sm:p-2'}`}
								aria-hidden="true"
							>
								<span class={`font-plex-mono tabular-nums text-sc-ink4/40 ${compact ? 'text-[10px]' : 'text-[11px]'}`}>{cell.dayOfMonth}</span>
							</div>
						{:else}
							<button
								type="button"
								disabled={!clickable}
								aria-label={label}
								aria-pressed={clickable ? isSelected : undefined}
								title={label}
								data-date={cell.date}
								style={entry ? heatStyle(amount, stats?.maxAbs ?? 0, palette) : undefined}
								class={`flex flex-col justify-between rounded border text-left transition-colors ${compact ? 'min-h-[42px] p-1' : 'min-h-[68px] p-1.5 sm:min-h-[84px] sm:p-2'} ${
									entry
										? ''
										: 'border-sc-line/70 bg-sc-bg/60'
								} ${clickable ? 'cursor-pointer hover:brightness-110 focus:outline-none focus:ring-1 focus:ring-sc-accent' : 'cursor-default'} ${
									isSelected ? 'ring-2 ring-sc-accent ring-offset-1 ring-offset-sc-panel' : ''
								} ${cell.isToday && !isSelected ? 'ring-1 ring-sc-accent/70' : ''}`}
								on:click={() => toggleDay(cell.date, !!entry)}
							>
								<div class="flex w-full items-center justify-between gap-1">
									<span class={`font-plex-mono tabular-nums leading-none ${compact ? 'text-[10px]' : 'text-[11px]'} ${cell.isToday ? 'font-semibold text-sc-accent' : entry ? 'text-sc-ink' : 'text-sc-ink3'}`}>
										{cell.dayOfMonth}
									</span>
									{#if !compact && record}
										<span class="hidden font-plex-mono text-[10px] leading-none text-sc-ink3/90 sm:inline">
											{record}
										</span>
									{/if}
								</div>

								{#if entry}
									<div class="min-w-0">
										<div class={`truncate font-plex-mono font-semibold tabular-nums leading-tight ${compact ? 'text-[10px]' : 'text-[11.5px] sm:text-[13px]'} ${pnlTextClass(amount, palette)}`}>
											{amount === null ? (!gross && entry.measured_count ? 'Partial' : 'Unknown') : formatCalendarUsd(amount, compact)}
										</div>
										<div class={`truncate leading-tight text-sc-ink2/80 ${compact ? 'text-[9px]' : 'text-[10px] sm:text-[11px]'}`}>
											{entry.trades} {compact ? 't' : entry.trades === 1 ? 'trade' : 'trades'}
										</div>
									</div>
								{/if}
							</button>
						{/if}
					{/each}

					{#if showWeeks && !compact}
						{@const weekAmount = gross ? week.grossPnl : week.netPnl}
						<div
							class={`hidden flex-col justify-center rounded border px-2 py-1.5 text-right md:flex ${
								week.tradingDays > 0 ? 'border-sc-line bg-sc-panel2/80' : 'border-sc-line/40 bg-sc-bg/30'
							}`}
							title={week.tradingDays > 0 ? `Week ${week.index + 1}: ${basisLabel} ${formatCalendarUsd(weekAmount)} over ${week.trades} trade${week.trades === 1 ? '' : 's'}` : `Week ${week.index + 1}: no closed trades`}
						>
							{#if week.tradingDays > 0}
								<span class={`font-plex-mono text-[12px] font-semibold tabular-nums ${pnlTextClass(weekAmount, palette)}`}>
									{weekAmount === null ? 'Incomplete' : formatCalendarUsd(weekAmount, true)}
								</span>
								<span class="text-[10px] text-sc-ink3">
									{week.trades} {week.trades === 1 ? 'trade' : 'trades'}
								</span>
							{:else}
								<span class="font-plex-mono text-[11px] text-sc-ink4">—</span>
							{/if}
						</div>
					{/if}
				{/each}
			</div>
		{/if}

		{#if !loading && !error && summary && summary.trades === 0}
			<p class={`text-center text-sc-ink3 ${compact ? 'pt-2 text-[11px]' : 'pt-3 text-xs'}`}>
				No closed trades in {formatMonthLabel(month)} for the current filter.
			</p>
		{/if}
	</div>
</div>

<style>
	.full { gap: 14px; }
	.full .month-nav button { min-width: 32px; min-height: 32px; border-radius: 8px; }
	.views, .full [aria-label="P&L basis"] {
		display: inline-flex; padding: 3px; background: #0b121d;
		border: 1px solid #253146; border-radius: 9px;
	}
	.full [role="group"] button { padding: 6px 11px; border-radius: 6px; font-size: 13px; }
	.full [role="group"] button:hover { color: #e6eef9; }
	.full [role="group"] button[aria-pressed="true"] { background: #1c314b; color: #8dbfff; }
	.full .summary > div, .full .month { border-radius: 13px; border-color: #253146; background: #101824; }
	.full .summary > div { min-width: 0; padding: 14px 16px; overflow-wrap: anywhere; }
	.full .summary > div:first-child { background: linear-gradient(120deg,#182b44,#101824); }
	.full .summary > div > div:first-child {
		font: inherit; font-size: 13px; letter-spacing: normal; text-transform: none;
	}
	.full .summary > div > div:nth-child(2) { font-size: 19px; margin: 6px 0; }
	.full .summary > div > div:last-child { font-size: 12px; }
	.full button[data-date] { min-width: 0; overflow: hidden; border-radius: 8px; }
	.full button[data-date] > div { max-width: 100%; }
	.day-list button {
		width: 100%; display: grid; align-items: center; text-align: left; padding: 12px;
		grid-template-columns: 80px 90px 1fr minmax(150px, 20%); gap: 10px;
		font-size: 14px; font-variant-numeric: tabular-nums; border-radius: 8px;
	}
	.day-list button + button { border-top: 1px solid #253146; }
	.day-list button:hover, .day-list button[aria-pressed="true"] { background: #1c314b; }
	.day-list strong { text-align: right; overflow-wrap: anywhere; }
	.range { height: 8px; border-radius: 6px; position: relative; background: #202c40; }
	.range::after { content: ''; position: absolute; inset: -3px auto -3px 50%; border-left: 1px solid #7790ae; }
	.range i { position: absolute; left: 50%; height: 100%; background: currentColor; border-radius: 5px; }
	.range i.loss { right: 50%; left: auto; }
	@container calendar-page (max-width: 720px) {
		.full .summary { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.full .summary > div { padding: 12px; }
		.full .summary > div > div:nth-child(2) { font-size: 16px; }
		.full .month-nav { width: 100%; }
		.full .month-nav h2 { min-width: 0; flex: 1; }
		.full button[data-date] { padding: 5px 2px; min-height: 55px; }
		.full .month > .grid { gap: 3px; }
		.day-list button { grid-template-columns: auto auto 1fr; padding: 10px 6px; font-size: 13px; }
		.range { grid-column: 1 / -1; grid-row: 2; height: 5px; }
	}
</style>
