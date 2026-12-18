import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import type { ForvenDailyPnlResponse } from '$lib/api';
import type { DeskFill } from '$lib/api/desk';
import {
	aggregateFillsByMonth,
	buildCalendarWeeks,
	formatCalendarUsd,
	heatStyle,
	shiftMonth,
} from '$lib/utils/pnlCalendar';
import PnlCalendar from '$lib/components/trading/PnlCalendar.svelte';

describe('pnlCalendar helpers', () => {
	it('shifts months across year boundaries', () => {
		expect(shiftMonth('2026-12', 1)).toBe('2027-01');
		expect(shiftMonth('2026-01', -1)).toBe('2025-12');
		expect(shiftMonth('2026-06', 2)).toBe('2026-08');
	});

	it('builds Monday-first weeks and aggregates in-month weekly totals', () => {
		// 2026-12-01 is a Tuesday -> Monday 2026-11-30 is leading pad.
		const weeks = buildCalendarWeeks(
			'2026-12',
			[
				{ date: '2026-12-01', net_pnl: 50, gross_pnl: 52, trades: 2, wins: 2, losses: 0, breakeven: 0, best: 30, worst: 20 },
				{ date: '2026-12-06', net_pnl: -20, gross_pnl: -18, trades: 1, wins: 0, losses: 1, breakeven: 0, best: -20, worst: -20 },
				// Out-of-month entry must not leak into week 1
				{ date: '2026-11-30', net_pnl: 999, gross_pnl: 999, trades: 1, wins: 1, losses: 0, breakeven: 0, best: 999, worst: 999 },
			],
			'2026-12-18'
		);
		expect(weeks[0].cells[0].date).toBe('2026-11-30');
		expect(weeks[0].cells[0].inMonth).toBe(false);
		expect(weeks[0].cells[1].date).toBe('2026-12-01');
		expect(weeks[0].cells[1].inMonth).toBe(true);
		expect(weeks[0].netPnl).toBe(30);
		expect(weeks[0].trades).toBe(3);
		expect(weeks[0].tradingDays).toBe(2);

		const allCells = weeks.flatMap((w) => w.cells);
		expect(allCells.filter((c) => c.inMonth)).toHaveLength(31);
		expect(allCells.find((c) => c.date === '2026-12-18')?.isToday).toBe(true);
	});

	it('aggregates desk fills for one UTC month and ignores non-closed or other months', () => {
		const fills = [
			{ id: '1', status: 'CLOSED', closed_at: '2026-12-02T05:00:00Z', net_pnl_usd: 120, gross_pnl_usd: 125 },
			{ id: '2', status: 'CLOSED', closed_at: '2026-12-02T19:00:00Z', net_pnl_usd: -20, gross_pnl_usd: -19 },
			{ id: '3', status: 'OPEN', closed_at: null, net_pnl_usd: null, gross_pnl_usd: null },
			{ id: '4', status: 'CLOSED', closed_at: '2026-11-29T23:59:59Z', net_pnl_usd: 500, gross_pnl_usd: 500 },
		] as unknown as DeskFill[];

		const res = aggregateFillsByMonth(fills, '2026-12');
		expect(res.days).toHaveLength(1);
		expect(res.days[0].date).toBe('2026-12-02');
		expect(res.days[0].net_pnl).toBe(100);
		expect(res.days[0].gross_pnl).toBe(106);
		expect(res.summary.green_days).toBe(1);
		expect(res.summary.red_days).toBe(0);
		expect(res.summary.best_day?.date).toBe('2026-12-02');
	});

	it('formats USD values and produces distinct heat styles', () => {
		expect(formatCalendarUsd(142.5)).toBe('+$142.50');
		expect(formatCalendarUsd(-38.1)).toBe('−$38.10');
		expect(formatCalendarUsd(1450, true)).toBe('+$1.5K');
		expect(heatStyle(100, 100, 'emerald')).toContain('16, 185, 129');
		expect(heatStyle(-100, 100, 'desk')).toContain('224, 102, 63');
		expect(heatStyle(0, 100, 'emerald')).toContain('149, 166, 189');
	});
});

describe('PnlCalendar component', () => {
	let target: HTMLDivElement;
	let app: ReturnType<typeof mount> | null = null;

	const sample: ForvenDailyPnlResponse = {
		month: '2026-12',
		timezone: 'UTC',
		days: [
			{ date: '2026-12-03', net_pnl: 142.5, gross_pnl: 148, trades: 3, wins: 2, losses: 1, breakeven: 0, best: 100, worst: -12.5 },
			{ date: '2026-12-09', net_pnl: -64.2, gross_pnl: -62, trades: 2, wins: 0, losses: 2, breakeven: 0, best: -20, worst: -44.2 },
		],
		summary: {
			net_pnl: 78.3,
			gross_pnl: 86,
			trades: 5,
			wins: 2,
			losses: 3,
			breakeven: 0,
			trading_days: 2,
			green_days: 1,
			red_days: 1,
			flat_days: 0,
			best_day: { date: '2026-12-03', net_pnl: 142.5, trades: 3 },
			worst_day: { date: '2026-12-09', net_pnl: -64.2, trades: 2 },
			max_abs_day_pnl: 142.5,
		},
	};

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
	});

	afterEach(() => {
		if (app) {
			unmount(app);
			app = null;
		}
		target.remove();
		vi.clearAllMocks();
	});

	it('renders month summary, active day cells, and disables empty days', async () => {
		app = mount(PnlCalendar, {
			target,
			props: { month: '2026-12', data: sample, todayKey: '2026-12-18' },
		});
		await tick();

		expect(target.textContent).toContain('December 2026');
		expect(target.textContent).toContain('+$78.30');
		expect(target.textContent).toContain('+$142.50');
		expect(target.textContent).toContain('−$64.20');

		const activeBtn = target.querySelector('button[data-date="2026-12-03"]') as HTMLButtonElement;
		const emptyBtn = target.querySelector('button[data-date="2026-12-04"]') as HTMLButtonElement;
		expect(activeBtn.disabled).toBe(false);
		expect(emptyBtn.disabled).toBe(true);
	});
});
