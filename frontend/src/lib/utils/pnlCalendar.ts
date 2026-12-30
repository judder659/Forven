/** Pure UTC calendar helpers, formatting and fill aggregation for the P&L calendar. */
import type { ForvenDailyPnlDayRef, ForvenDailyPnlEntry, ForvenDailyPnlResponse } from '$lib/api';
import { hasMissingNet, measuredNet } from '$lib/utils/netMeasurement';
import type { DeskFill } from '$lib/api/desk';
import { MINUS, num, parseTs } from '$lib/utils/tradingDesk/format';

export type CalendarPalette = 'emerald' | 'desk';
export type CalendarBasis = 'net' | 'gross';

/** Use one basis throughout the month, including weeks and rankings. */
export function defaultCalendarBasis(data: ForvenDailyPnlResponse | null): CalendarBasis {
	if (data && data.summary.trades > 0 && (hasMissingNet(data.summary) || data.summary.net_pnl == null)
		&& Number.isFinite(data.summary.gross_pnl) && data.days.every(day => Number.isFinite(day.gross_pnl))) {
		return 'gross';
	}
	return 'net';
}

export function calendarAmount(row: ForvenDailyPnlEntry | ForvenDailyPnlResponse['summary'], basis: CalendarBasis): number | null {
	const amount = basis === 'gross' ? row.gross_pnl : hasMissingNet(row) ? null : row.net_pnl;
	return Number.isFinite(amount) ? amount : null;
}

export function calendarDayStats(data: ForvenDailyPnlResponse, basis: CalendarBasis) {
	// Preserve the server's rankings from unrounded net amounts.
	if (basis === 'net') {
		const s = data.summary;
		return {
			green: s.green_days, red: s.red_days, flat: s.flat_days, maxAbs: s.max_abs_day_pnl,
			best: s.best_day && { date: s.best_day.date, amount: s.best_day.net_pnl },
			worst: s.worst_day && { date: s.worst_day.date, amount: s.worst_day.net_pnl },
		};
	}
	let green = 0, red = 0, flat = 0, maxAbs = 0;
	let best: { date: string; amount: number } | null = null;
	let worst: { date: string; amount: number } | null = null;
	for (const day of data.days) {
		const amount = calendarAmount(day, basis);
		if (amount === null) continue;
		if (amount > 0) green++;
		else if (amount < 0) red++;
		else flat++;
		maxAbs = Math.max(maxAbs, Math.abs(amount));
		if (!best || amount > best.amount) best = { date: day.date, amount };
		if (!worst || amount < worst.amount) worst = { date: day.date, amount };
	}
	return { green, red, flat, maxAbs, best, worst };
}

export interface CalendarCell {
	/** YYYY-MM-DD in UTC. */
	date: string;
	dayOfMonth: number;
	inMonth: boolean;
	isToday: boolean;
	entry: ForvenDailyPnlEntry | null;
}

export interface CalendarWeek {
	index: number;
	cells: CalendarCell[];
	/** Sum of net P&L across in-month days in this Mon–Sun row. */
	netPnl: number | null;
	grossPnl: number | null;
	trades: number;
	tradingDays: number;
}

export const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'] as const;

const nf0 = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function pad2(value: number): string {
	return String(value).padStart(2, '0');
}

export function dateKeyUtc(value: Date | number = Date.now()): string {
	const d = value instanceof Date ? value : new Date(value);
	return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}`;
}

export function monthKeyUtc(value: Date | number = Date.now()): string {
	const d = value instanceof Date ? value : new Date(value);
	return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}`;
}

export function parseMonthKey(month: string): { year: number; monthIndex: number } {
	const match = /^(\d{4})-(\d{2})$/.exec(String(month || '').trim());
	if (match) {
		const year = Number(match[1]);
		const m = Number(match[2]);
		if (m >= 1 && m <= 12) return { year, monthIndex: m - 1 };
	}
	const now = new Date();
	return { year: now.getUTCFullYear(), monthIndex: now.getUTCMonth() };
}

export function shiftMonth(month: string, delta: number): string {
	const { year, monthIndex } = parseMonthKey(month);
	const shifted = new Date(Date.UTC(year, monthIndex + delta, 1));
	return `${shifted.getUTCFullYear()}-${pad2(shifted.getUTCMonth() + 1)}`;
}

export function formatMonthLabel(month: string): string {
	const { year, monthIndex } = parseMonthKey(month);
	return new Date(Date.UTC(year, monthIndex, 1)).toLocaleDateString('en-US', {
		month: 'long',
		year: 'numeric',
		timeZone: 'UTC',
	});
}

export function formatDayLabel(dateKey: string): string {
	const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateKey || '').trim());
	if (!match) return dateKey;
	const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
	return d.toLocaleDateString('en-US', {
		weekday: 'short',
		month: 'short',
		day: 'numeric',
		year: 'numeric',
		timeZone: 'UTC',
	});
}

export function formatShortDate(dateKey: string): string {
	const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateKey || '').trim());
	if (!match) return dateKey;
	const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
	return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

/** Signed USD label tailored for calendar cells; switches to compact K/M when wide. */
export function formatCalendarUsd(value: number | null, compact = false): string {
	if (value === null || !Number.isFinite(value)) return '—';
	const abs = Math.abs(value);
	const sign = value < 0 ? MINUS : value > 0 ? '+' : '';
	if (abs >= 1_000_000) return `${sign}$${nf1.format(abs / 1_000_000)}M`;
	if (abs >= 10_000 || (compact && abs >= 1_000)) return `${sign}$${nf1.format(abs / 1_000)}K`;
	if (compact && abs >= 100) return `${sign}$${nf0.format(abs)}`;
	return `${sign}$${nf2.format(abs)}`;
}

export function pnlTextClass(value: number | null | undefined, palette: CalendarPalette = 'emerald'): string {
	if (value === null || value === undefined || value === 0 || !Number.isFinite(value)) {
		return 'text-sc-ink3';
	}
	if (palette === 'desk') {
		return value > 0 ? 'text-[#5ccac4]' : 'text-[#f2956f]';
	}
	return value > 0 ? 'text-emerald-400' : 'text-red-400';
}

/** Heat-tinted background and border rgba scaled by sqrt(|pnl| / maxAbs). */
export function heatStyle(netPnl: number | null, maxAbs: number, palette: CalendarPalette = 'emerald'): string {
	if (netPnl === null) return 'border-style: dashed;';
	if (!Number.isFinite(netPnl) || netPnl === 0) {
		return 'background-color: rgba(149, 166, 189, 0.08); border-color: rgba(149, 166, 189, 0.28);';
	}
	const ratio = maxAbs > 0 ? Math.min(1, Math.abs(netPnl) / maxAbs) : 1;
	const strength = Math.sqrt(ratio);
	const bgAlpha = (0.1 + strength * 0.22).toFixed(3);
	const borderAlpha = (0.28 + strength * 0.38).toFixed(3);
	const rgb =
		palette === 'desk'
			? netPnl > 0
				? '19, 154, 159'
				: '224, 102, 63'
			: netPnl > 0
				? '16, 185, 129'
				: '239, 68, 68';
	return `background-color: rgba(${rgb}, ${bgAlpha}); border-color: rgba(${rgb}, ${borderAlpha});`;
}

/** Build Mon–Sun calendar rows for `month` (YYYY-MM), with weekly totals over in-month days. */
export function buildCalendarWeeks(
	month: string,
	days: ForvenDailyPnlEntry[],
	todayKey: string = dateKeyUtc()
): CalendarWeek[] {
	const { year, monthIndex } = parseMonthKey(month);
	const first = new Date(Date.UTC(year, monthIndex, 1));
	const daysInMonth = new Date(Date.UTC(year, monthIndex + 1, 0)).getUTCDate();
	// Convert JS Sunday=0..Saturday=6 to Monday=0..Sunday=6.
	const lead = (first.getUTCDay() + 6) % 7;
	const totalCells = Math.ceil((lead + daysInMonth) / 7) * 7;

	const byDate = new Map<string, ForvenDailyPnlEntry>();
	for (const entry of days) byDate.set(entry.date, entry);

	const weeks: CalendarWeek[] = [];
	for (let offset = 0; offset < totalCells; offset += 7) {
		const cells: CalendarCell[] = [];
		let netPnl: number | null = 0;
		let grossPnl: number | null = 0;
		let trades = 0;
		let tradingDays = 0;
		for (let col = 0; col < 7; col += 1) {
			const dayNum = offset + col - lead + 1;
			const cursor = new Date(Date.UTC(year, monthIndex, dayNum));
			const inMonth = cursor.getUTCMonth() === monthIndex && cursor.getUTCFullYear() === year;
			const key = dateKeyUtc(cursor);
			const entry = inMonth ? byDate.get(key) ?? null : null;
			if (entry) {
				const net = calendarAmount(entry, 'net');
				const gross = calendarAmount(entry, 'gross');
				netPnl = netPnl === null || net === null ? null : netPnl + net;
				grossPnl = grossPnl === null || gross === null ? null : grossPnl + gross;
				trades += entry.trades;
				tradingDays += 1;
			}
			cells.push({
				date: key,
				dayOfMonth: cursor.getUTCDate(),
				inMonth,
				isToday: key === todayKey,
				entry,
			});
		}
		weeks.push({
			index: weeks.length,
			cells,
			netPnl: roundUsd(netPnl),
			grossPnl: roundUsd(grossPnl),
			trades,
			tradingDays,
		});
	}
	return weeks;
}

function roundUsd(amount: number | null): number | null {
	return amount === null ? null : Math.round(amount * 10_000) / 10_000;
}

function totals(trades: number, measured: number, net: number) {
	const incomplete = trades - measured;
	const status = !trades ? 'no_closes' : !incomplete ? 'complete' : measured ? 'partial' : 'unavailable';
	return {
		net_pnl: incomplete ? null : roundUsd(net),
		measured_net_pnl_usd: measured ? roundUsd(net) : null,
		measured_count: measured,
		incomplete_count: incomplete,
		measurement_status: status,
	} as const;
}

/** One day can contain both measured and unresolved closes. Only complete days
 * participate in calendar rankings. Counts and month sums use unrounded fills. */
export function aggregateFillsByMonth(fills: DeskFill[], month: string): ForvenDailyPnlResponse {
	const prefix = `${month}-`;
	const map = new Map<string, DeskFill[]>();
	for (const fill of fills) {
		if (String(fill.status ?? '').toUpperCase() !== 'CLOSED') continue;
		const closedMs = parseTs(fill.closed_at);
		if (closedMs === null) continue;
		const key = dateKeyUtc(closedMs);
		if (!key.startsWith(prefix)) continue;
		const list = map.get(key) ?? [];
		list.push(fill);
		map.set(key, list);
	}

	const days: ForvenDailyPnlEntry[] = [];
	let totalNet = 0;
	let totalGross: number | null = 0;
	let totalTrades = 0;
	let totalWins = 0;
	let totalLosses = 0;
	let totalBreakeven = 0;
	let greenDays = 0;
	let redDays = 0;
	let flatDays = 0;
	let maxAbs = 0;
	let bestDay: ForvenDailyPnlDayRef | null = null;
	let worstDay: ForvenDailyPnlDayRef | null = null;

	for (const [date, rows] of [...map].sort(([a], [b]) => a.localeCompare(b))) {
		const trades = rows.length;
		let gross: number | null = 0;
		let net = 0, wins = 0, losses = 0, breakeven = 0;
		let best: number | null = null, worst: number | null = null;
		for (const row of rows) {
			const amount = measuredNet(row);
			const raw = num(row.gross_pnl_usd);
			gross = gross === null || raw === null ? null : gross + raw;
			if (amount === null) continue;
			net += amount;
			if (amount > 0) wins += 1;
			else if (amount < 0) losses += 1;
			else breakeven += 1;
			best = best === null ? amount : Math.max(best, amount);
			worst = worst === null ? amount : Math.min(worst, amount);
		}
		const day = totals(trades, wins + losses + breakeven, net);
		days.push({
			date, trades, wins, losses, breakeven, ...day, gross_pnl: roundUsd(gross),
			best: roundUsd(best), worst: roundUsd(worst),
		});
		totalTrades += trades;
		totalWins += wins;
		totalLosses += losses;
		totalBreakeven += breakeven;
		totalNet += net;
		totalGross = totalGross === null || gross === null ? null : totalGross + gross;
		if (day.net_pnl === null) continue;
		if (net > 0) greenDays += 1;
		else if (net < 0) redDays += 1;
		else flatDays += 1;
		maxAbs = Math.max(maxAbs, Math.abs(net));
		if (!bestDay || net > bestDay.net_pnl) bestDay = { date, net_pnl: net, trades };
		if (!worstDay || net < worstDay.net_pnl) worstDay = { date, net_pnl: net, trades };
	}
	return {
		month, timezone: 'UTC', days,
		summary: {
			...totals(totalTrades, totalWins + totalLosses + totalBreakeven, totalNet),
			gross_pnl: roundUsd(totalGross),
			trades: totalTrades, wins: totalWins, losses: totalLosses, breakeven: totalBreakeven,
			trading_days: days.length, green_days: greenDays, red_days: redDays, flat_days: flatDays,
			best_day: bestDay, worst_day: worstDay, max_abs_day_pnl: Math.round(maxAbs * 10_000) / 10_000,
		},
	};
}
