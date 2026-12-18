/** Pure UTC calendar helpers, formatting and fill aggregation for the P&L calendar. */
import type { ForvenDailyPnlDayRef, ForvenDailyPnlEntry, ForvenDailyPnlResponse } from '$lib/api';
import type { DeskFill } from '$lib/api/desk';
import { MINUS, num, parseTs } from '$lib/utils/tradingDesk/format';

export type CalendarPalette = 'emerald' | 'desk';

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
	netPnl: number;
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
export function formatCalendarUsd(value: number, compact = false): string {
	if (!Number.isFinite(value)) return '—';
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
export function heatStyle(netPnl: number, maxAbs: number, palette: CalendarPalette = 'emerald'): string {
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
		let netPnl = 0;
		let trades = 0;
		let tradingDays = 0;
		for (let col = 0; col < 7; col += 1) {
			const dayNum = offset + col - lead + 1;
			const cursor = new Date(Date.UTC(year, monthIndex, dayNum));
			const inMonth = cursor.getUTCMonth() === monthIndex && cursor.getUTCFullYear() === year;
			const key = dateKeyUtc(cursor);
			const entry = inMonth ? byDate.get(key) ?? null : null;
			if (entry) {
				netPnl += entry.net_pnl;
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
			netPnl: Math.round(netPnl * 10_000) / 10_000,
			trades,
			tradingDays,
		});
	}
	return weeks;
}

/** Aggregate already-loaded trading desk fills into a DailyPnlResponse for one UTC month. */
export function aggregateFillsByMonth(fills: DeskFill[], month: string): ForvenDailyPnlResponse {
	const prefix = `${month}-`;
	const map = new Map<string, ForvenDailyPnlEntry>();

	for (const fill of fills) {
		if (String(fill.status ?? '').toUpperCase() !== 'CLOSED') continue;
		const closedMs = parseTs(fill.closed_at);
		const net = num(fill.net_pnl_usd);
		if (closedMs === null || net === null) continue;
		const key = dateKeyUtc(closedMs);
		if (!key.startsWith(prefix)) continue;
		const gross = num(fill.gross_pnl_usd) ?? net;
		const existing = map.get(key) ?? {
			date: key,
			net_pnl: 0,
			gross_pnl: 0,
			trades: 0,
			wins: 0,
			losses: 0,
			breakeven: 0,
			best: null,
			worst: null,
		};
		existing.net_pnl += net;
		existing.gross_pnl += gross;
		existing.trades += 1;
		if (net > 0) existing.wins += 1;
		else if (net < 0) existing.losses += 1;
		else existing.breakeven += 1;
		existing.best = existing.best === null ? net : Math.max(existing.best, net);
		existing.worst = existing.worst === null ? net : Math.min(existing.worst, net);
		map.set(key, existing);
	}

	const days = [...map.values()]
		.sort((a, b) => a.date.localeCompare(b.date))
		.map((d) => ({
			...d,
			net_pnl: Math.round(d.net_pnl * 10_000) / 10_000,
			gross_pnl: Math.round(d.gross_pnl * 10_000) / 10_000,
			best: d.best !== null ? Math.round(d.best * 10_000) / 10_000 : null,
			worst: d.worst !== null ? Math.round(d.worst * 10_000) / 10_000 : null,
		}));

	let totalNet = 0;
	let totalGross = 0;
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

	for (const d of days) {
		totalNet += d.net_pnl;
		totalGross += d.gross_pnl;
		totalTrades += d.trades;
		totalWins += d.wins;
		totalLosses += d.losses;
		totalBreakeven += d.breakeven;
		if (d.net_pnl > 0) greenDays += 1;
		else if (d.net_pnl < 0) redDays += 1;
		else flatDays += 1;
		if (Math.abs(d.net_pnl) > maxAbs) maxAbs = Math.abs(d.net_pnl);
		if (!bestDay || d.net_pnl > bestDay.net_pnl) {
			bestDay = { date: d.date, net_pnl: d.net_pnl, trades: d.trades };
		}
		if (!worstDay || d.net_pnl < worstDay.net_pnl) {
			worstDay = { date: d.date, net_pnl: d.net_pnl, trades: d.trades };
		}
	}

	return {
		month,
		timezone: 'UTC',
		days,
		summary: {
			net_pnl: Math.round(totalNet * 10_000) / 10_000,
			gross_pnl: Math.round(totalGross * 10_000) / 10_000,
			trades: totalTrades,
			wins: totalWins,
			losses: totalLosses,
			breakeven: totalBreakeven,
			trading_days: days.length,
			green_days: greenDays,
			red_days: redDays,
			flat_days: flatDays,
			best_day: bestDay,
			worst_day: worstDay,
			max_abs_day_pnl: Math.round(maxAbs * 10_000) / 10_000,
		},
	};
}
