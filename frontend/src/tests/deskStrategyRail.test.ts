import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import DeskStrategyRail from '../lib/components/trading/desk/DeskStrategyRail.svelte';
import type { DeskRow } from '../lib/utils/tradingDesk/rows';
import type { LifecycleStrategy } from '../lib/api';

function makeRow(overrides: Partial<DeskRow> = {}): DeskRow {
	return {
		session: {
			id: 'sess-1',
			strategy_id: 'S20451',
			strategy_name: 'absorption_reclaim_continuation',
			symbol: 'ADA/USDT',
			timeframe: '4h',
			status: 'running',
			trade_mode: 'both',
			leverage: 1,
		} as unknown as DeskRow['session'],
		sid: 'S20451',
		asset: 'ADA',
		name: 'Absorption reclaim continuation',
		timeframe: '4h',
		fleet: null,
		state: 'in_position',
		legs: [],
		legMath: [],
		mark: 0.144,
		openPnl: 0.12,
		stats: {
			trades: 1,
			wins: 0,
			losses: 1,
			winRate: 0,
			realizedPnl: 0.01,
			grossProfit: 0.01,
			grossLoss: 0,
			profitFactor: null,
			avgWin: null,
			avgLoss: null,
			expectancy: 0.01,
			totalCosts: 0,
			firstAt: null,
			lastAt: null,
			maxDrawdownUsd: 0,
		} as unknown as DeskRow['stats'],
		perf: {
			total: 0.01,
			realized: 0.01,
			open: 0.12,
			openCosts: 0,
			returnPct: 0,
			returnBasis: 'on slice',
			balance: null,
			capital: 1000,
			since: null,
			trades: 1,
			wins: 0,
			curve: [{ value: 1000 }, { value: 1000.01 }],
			base: 1000,
		} as unknown as DeskRow['perf'],
		expectation: null,
		...overrides,
	};
}

async function clickStrategyLink(link: HTMLElement) {
	// Observe the real navigation request without asking jsdom to load a page.
	const navigate = vi.fn((event: Event) => {
		expect(event.defaultPrevented).toBe(false);
		event.preventDefault();
	});
	link.addEventListener('click', navigate, { once: true });
	await fireEvent.click(link);
	expect(navigate).toHaveBeenCalledOnce();
}

describe('DeskStrategyRail strategy container links', () => {
	afterEach(() => cleanup());

	it('links the strategy ID to the strategy container in paper mode without triggering card select', async () => {
		const onSelect = vi.fn();
		render(DeskStrategyRail, {
			props: {
				mode: 'paper',
				rows: [makeRow()],
				selectedId: null,
			},
			events: { select: (e: CustomEvent<string>) => onSelect(e.detail) },
		} as never);

		const link = screen.getByTestId('desk-rail-strategy-link');
		expect(link.tagName).toBe('A');
		expect(link.textContent?.trim()).toBe('S20451');
		expect(link.getAttribute('href')).toBe('/lab/strategy/S20451?returnTo=%2Fpaper-trades');

		await clickStrategyLink(link);
		expect(onSelect).not.toHaveBeenCalled();

		await fireEvent.click(screen.getByTestId('desk-rail-item'));
		expect(onSelect).toHaveBeenCalledWith('sess-1');
	});

	it('links the strategy ID to the strategy container in live mode with live returnTo', async () => {
		const onSelect = vi.fn();
		render(DeskStrategyRail, {
			props: {
				mode: 'live',
				rows: [makeRow()],
				selectedId: null,
			},
			events: { select: (e: CustomEvent<string>) => onSelect(e.detail) },
		} as never);

		const link = screen.getByTestId('desk-rail-strategy-link');
		expect(link.getAttribute('href')).toBe('/lab/strategy/S20451?returnTo=%2Flive-trades');

		await clickStrategyLink(link);
		expect(onSelect).not.toHaveBeenCalled();
	});

	it('links archived strategy IDs in paper mode to the strategy container', async () => {
		const onSelectArchived = vi.fn();
		const archived: LifecycleStrategy[] = [
			{
				id: 'S20451',
				display_id: 'S20451',
				name: 'Absorption reclaim',
				symbol: 'ADA/USDT',
				state: 'archived',
				updated_at: '2026-11-30T12:00:00Z',
				blocked_reason: null,
			} as unknown as LifecycleStrategy,
		];
		render(DeskStrategyRail, {
			props: {
				mode: 'paper',
				rows: [],
				filter: 'archived',
				archived,
			},
			events: { selectArchived: (e: CustomEvent<LifecycleStrategy>) => onSelectArchived(e.detail) },
		} as never);

		const link = screen.getByTestId('desk-rail-strategy-link');
		expect(link.getAttribute('href')).toBe('/lab/strategy/S20451?returnTo=%2Fpaper-trades');

		await clickStrategyLink(link);
		expect(onSelectArchived).not.toHaveBeenCalled();
	});
});
