import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { within } from '@testing-library/svelte';
import { mount, tick, unmount } from 'svelte';
import type { ForvenDailyPnlResponse } from '$lib/api';
import type { DeskFill } from '$lib/api/desk';
import {
	aggregateFillsByMonth,
	buildCalendarWeeks,
	defaultCalendarBasis,
	formatCalendarUsd,
	heatStyle,
	shiftMonth,
} from '$lib/utils/pnlCalendar';
import PnlCalendar from '$lib/components/trading/PnlCalendar.svelte';
import { calendarScope, paperMonitoring } from '$lib/utils/monitoringScope';
import CalendarPage from '../routes/pnl-calendar/+page.svelte';
import { ApiError } from '$lib/api/core';

const api = vi.hoisted(() => ({ getForvenDailyPnl: vi.fn(), getForvenDailyPnlTrades: vi.fn(), goto: vi.fn() }));
vi.mock('$lib/api', () => api);
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$app/stores', async () => {
	const { readable } = await import('svelte/store');
	return { page: readable({ url: new URL('http://localhost/pnl-calendar?month=2026-12&mode=live') }) };
});

describe('pnlCalendar helpers', () => {
	it('respects paper entry links, legacy modes, and direct live monitoring defaults', () => {
		const url = (path: string) => new URL(path, 'http://localhost');
		expect(calendarScope(url('/pnl-calendar?scope=paper'))).toBe('paper');
		expect(calendarScope(url('/pnl-calendar?mode=all'))).toBe('all');
		expect(calendarScope(url('/pnl-calendar?mode=paper'))).toBe('paper');
		expect(calendarScope(url('/pnl-calendar'))).toBe('live');
		for (const link of ['/paper-trades', '/risk?scope=paper', '/pnl-calendar?mode=paper']) {
			expect(paperMonitoring(url(link), false)).toBe(true);
		}
		for (const link of ['/live-trades', '/risk', '/risk?scope=live', '/pnl-calendar']) {
			expect(paperMonitoring(url(link), true)).toBe(false);
		}
		expect(paperMonitoring(url('/'), true)).toBe(true);
		expect(paperMonitoring(url('/'), false)).toBe(false);
	});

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
		expect(weeks[0].grossPnl).toBe(34);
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

	it('keeps an unknown gross amount unavailable across the whole day and month', () => {
		const fills = [
			{ status: 'CLOSED', closed_at: '2026-12-02T05:00:00Z', net_pnl_usd: 7, gross_pnl_usd: null },
			{ status: 'CLOSED', closed_at: '2026-12-02T06:00:00Z', net_pnl_usd: -1, gross_pnl_usd: 2 },
			{ status: 'CLOSED', closed_at: '2026-12-03T06:00:00Z', net_pnl_usd: -1, gross_pnl_usd: 0 },
		] as DeskFill[];

		const res = aggregateFillsByMonth(fills, '2026-12');
		expect(res.days[0].gross_pnl).toBeNull();
		expect(res.days[1].gross_pnl).toBe(0);
		expect(res.summary.net_pnl).toBe(5);
		expect(res.summary.gross_pnl).toBeNull();
		expect(formatCalendarUsd(res.summary.gross_pnl)).toBe('—');
		expect(formatCalendarUsd(0)).toBe('$0.00');
	});

	it('does not mix bases or default to gross when neither basis covers the month', () => {
		const data = aggregateFillsByMonth([
			{ status: 'CLOSED', closed_at: '2026-12-02T01:00Z', gross_pnl_usd: null, net_pnl_usd: -3 },
			{ status: 'CLOSED', closed_at: '2026-12-03T01:00Z', gross_pnl_usd: 2, net_pnl_usd: null },
		] as DeskFill[], '2026-12');
		expect(defaultCalendarBasis(data)).toBe('net');
		expect(buildCalendarWeeks('2026-12', data.days)[0]).toMatchObject({ netPnl: null, grossPnl: null });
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
		expect(target.textContent).toContain('Monthly Net P&L');
		expect(target.textContent).toContain('+$78.30');
		expect(target.textContent).toContain('+$142.50');
		expect(target.textContent).toContain('−$64.20');

		const activeBtn = target.querySelector('button[data-date="2026-12-03"]') as HTMLButtonElement;
		const emptyBtn = target.querySelector('button[data-date="2026-12-04"]') as HTMLButtonElement;
		expect(activeBtn.disabled).toBe(false);
		expect(emptyBtn.disabled).toBe(true);
	});

	it('shows gross across the live month and both amounts in the selected day without fabricating net', async () => {
		const fills = Array.from({ length: 145 }, (_, i) => ({
			status: 'CLOSED', id: String(i),
			closed_at: i === 0 ? '2026-12-01T10:00Z' : i < 112 ? '2026-12-04T10:00Z' : '2026-12-23T10:00Z',
			gross_pnl_usd: i === 0 ? 12 : i === 1 ? -3 : i === 112 ? 0.93 : 0,
			net_pnl_usd: i < 112 ? null : i === 112 ? -10.10 : 0,
			measurement_status: i < 112 ? 'unavailable' : 'complete',
		})) as DeskFill[];
		api.getForvenDailyPnl.mockResolvedValue(aggregateFillsByMonth(fills, '2026-12'));
		api.getForvenDailyPnlTrades.mockResolvedValue({ date: '2026-12-01', total: 1, trades: [{ ...fills[0], execution_type: 'live' }] });
		app = mount(CalendarPage, { target });
		await vi.waitFor(() => expect(target.textContent).toContain('33 of 145 closes measured'));
		expect(target.textContent).toContain('Measured net subtotal −$10.10');
		expect(target.querySelector('[data-testid=pnl-calendar-summary]')?.textContent).toContain('+$9.93');
		expect(target.querySelector('[title^="Week 1:"]')?.textContent).toContain('+$9.00');
		const complete = target.querySelector('[data-date="2026-12-23"]')!;
		expect(complete.textContent).toContain('+$0.93');
		expect(target.textContent).not.toMatch(/Unknown|Incomplete|Partial/);
		target.querySelector<HTMLButtonElement>('[data-date="2026-12-01"]')!.click();
		await vi.waitFor(() => expect(target.querySelector('tbody')?.textContent).toContain('+$12.00'));
		expect(target.querySelector('tbody')?.textContent).toContain('Unavailable');
		expect(api.getForvenDailyPnlTrades).toHaveBeenCalledWith('2026-12-01', expect.objectContaining({ execution_type: 'live' }));
		within(target).getByRole('button', { name: 'Net' }).click();
		await tick();
		expect(complete.textContent).toContain('−$10.10');
		expect(target.querySelector('[data-date="2026-12-01"]')?.textContent).toContain('Unknown');
		expect(target.querySelector('[title^="Week 1:"]')?.textContent).toContain('Incomplete');
		expect(api.getForvenDailyPnl).toHaveBeenCalledTimes(1);
		api.getForvenDailyPnlTrades.mockResolvedValueOnce({
			date: '2026-12-23', total: 1, trades: [{ ...fills[112], execution_type: 'live', fees_usd: 0.0312, funding_usd: -0.0014 }],
		});
		(complete as HTMLButtonElement).click();
		await vi.waitFor(() => expect(target.querySelector('tbody')?.textContent).toContain('$0.0312'));
		expect(target.querySelector('tbody')?.textContent).toContain('−$0.0014');
	});

	it('keeps the chosen month in its URL and invalidates a day when monthly access is withdrawn', async () => {
		let finish!: (result: unknown) => void;
		api.getForvenDailyPnl.mockResolvedValueOnce(sample).mockRejectedValueOnce(new ApiError(403, 'Access withdrawn'));
		api.getForvenDailyPnlTrades.mockReturnValue(new Promise(resolve => { finish = resolve; }));
		app = mount(CalendarPage, { target });
		await vi.waitFor(() => expect(target.querySelector('[data-date="2026-12-03"]')).toBeEnabled());
		within(target).getByRole('button', { name: 'Previous month' }).click();
		expect(api.goto.mock.calls[0][0].searchParams.get('month')).toBe('2026-11');
		target.querySelector<HTMLButtonElement>('[data-date="2026-12-03"]')!.click();
		await tick();
		within(target).getByRole('button', { name: 'Refresh' }).click();
		await vi.waitFor(() => expect(target.querySelector('[role="alert"]')).toHaveTextContent('Access withdrawn'));
		finish({ date: '2026-12-03', trades: [], total: 0 });
		await tick();
		expect(target.querySelector('[data-testid="pnl-calendar-day-detail"]')).toBeNull();
		const summary = target.querySelector('[data-testid="pnl-calendar-summary"]');
		expect(summary).toHaveTextContent('Month summary unavailable');
		expect(summary).not.toHaveTextContent('No closed trades');
	});

	it('clears private totals when day access is withdrawn ahead of an in-flight month refresh', async () => {
		let finishMonth!: (value: ForvenDailyPnlResponse) => void;
		const staleMonth = new Promise<ForvenDailyPnlResponse>(resolve => { finishMonth = resolve; });
		api.getForvenDailyPnl.mockResolvedValueOnce(sample).mockReturnValueOnce(staleMonth).mockResolvedValueOnce(sample);
		api.getForvenDailyPnlTrades.mockResolvedValueOnce({ date: '2026-12-03', trades: [], total: 0 })
			.mockRejectedValueOnce(new ApiError(403, 'Day access withdrawn'));
		app = mount(CalendarPage, { target });
		await vi.waitFor(() => expect(target.querySelector('[data-date="2026-12-03"]')).toBeEnabled());
		target.querySelector<HTMLButtonElement>('[data-date="2026-12-03"]')!.click();
		await tick();
		within(target).getByRole('button', { name: 'Refresh' }).click();
		await vi.waitFor(() => expect(target.textContent).toContain('Day access withdrawn'));

		const summary = target.querySelector('[data-testid="pnl-calendar-summary"]');
		expect(summary).toHaveTextContent('Month summary unavailable');
		expect(target.querySelector('[data-testid="pnl-calendar-day-detail"]')).toBeNull();
		finishMonth(sample);
		await tick();
		expect(summary).toHaveTextContent('Month summary unavailable');
		within(target).getByRole('button', { name: 'Refresh' }).click();
		await vi.waitFor(() => expect(target.querySelector('[data-date="2026-12-03"]')).toBeEnabled());
	});

	it('distinguishes unknown closes, incomplete periods and measured zero', async () => {
		const fills = [
			{ status: 'CLOSED', closed_at: '2026-12-02T01:00Z', gross_pnl_usd: 1, net_pnl_usd: -1, measurement_status: 'complete' },
			{ status: 'CLOSED', closed_at: '2026-12-02T19:00Z', gross_pnl_usd: 30, net_pnl_usd: null, measurement_status: 'unavailable' },
			{ status: 'CLOSED', closed_at: '2026-12-03T19:00Z', gross_pnl_usd: 30, net_pnl_usd: 30, measurement_status: 'unavailable' },
			{ status: 'CLOSED', closed_at: '2026-12-11T19:00Z', gross_pnl_usd: 0, net_pnl_usd: 0, measurement_status: 'complete' },
		] as DeskFill[];
		const data = aggregateFillsByMonth(fills, '2026-12');
		expect(data.summary).toMatchObject({
			trades: 4, measured_count: 2, incomplete_count: 2, wins: 0, losses: 1, breakeven: 1,
			measurement_status: 'partial', measured_net_pnl_usd: -1, net_pnl: null,
			red_days: 0, green_days: 0, flat_days: 1, best_day: { date: '2026-12-11' }, worst_day: { date: '2026-12-11' },
		});
		expect(data.days[1]).toMatchObject({ measurement_status: 'unavailable', measured_net_pnl_usd: null, breakeven: 0 });
		const weeks = buildCalendarWeeks('2026-12', data.days);
		expect(weeks[0].netPnl).toBeNull();
		expect(weeks[1].netPnl).toBe(0);
		app = mount(PnlCalendar, { target, props: { month: '2026-12', data, todayKey: '2026-12-18' } });
		await tick();
		expect(target.querySelector('[data-testid=pnl-coverage]')?.textContent).toContain('2 of 4 closes measured');
		expect(weeks[0].grossPnl).toBe(61);
		expect(target.textContent).toContain('Monthly Gross P&L');
		expect(target.textContent).toContain('Before fees & funding');
		expect(target.textContent).toContain('+$61.00');
		expect(target.querySelector('[data-date="2026-12-02"]')?.textContent).toContain('+$31.00');
		expect(target.querySelector('[data-date="2026-12-03"]')?.textContent).toContain('+$30.00');
		expect(target.querySelector('[data-date="2026-12-03"]')?.getAttribute('style')).toContain('16, 185, 129');
		expect(target.querySelector('[data-testid=pnl-calendar-summary]')?.textContent).toContain('2W');
		expect(target.querySelector('[data-testid=pnl-calendar-summary]')?.textContent).toContain('Dec 2 · Dec 11');
		expect(target.textContent).not.toContain('0W/0L');
		expect(within(target).getByRole('button', { name: 'Gross' }).getAttribute('aria-pressed')).toBe('true');
		within(target).getByRole('button', { name: 'Net' }).click();
		await tick();
		expect(target.textContent).toContain('Monthly Net P&L');
		expect(target.textContent).toContain('Incomplete');
		expect(target.querySelector('[data-date="2026-12-02"]')?.textContent).toContain('Partial');
		expect(target.querySelector('[data-date="2026-12-03"]')?.textContent).toContain('Unknown');
		expect(target.querySelector('[data-date="2026-12-11"]')?.textContent).toContain('$0.00');
		expect(target.textContent).not.toContain('+$30.00');
	});
});
