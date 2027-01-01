import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import type { LiveFleetStrategy } from '$lib/api/dashboard';
import LivePositions from '$lib/components/dashboard/LivePositions.svelte';
import LiveStrategiesTable from '$lib/components/dashboard/LiveStrategiesTable.svelte';

afterEach(cleanup);

it('distinguishes unpriced positions and unknown stops from a recorded missing stop', async () => {
	render(LivePositions, {
		trades: [
			{ id: '1', asset: 'DOGE', strategy_id: 'S10', direction: 'short', entry_price: .045, size: 100 },
			{ id: '2', asset: 'SOL', strategy_id: 'S11', direction: 'long', entry_price: 120, size: 1 },
			{ id: '3', asset: 'BTC', strategy_id: 'bot:1', direction: 'long', entry_price: 70000, size: .001 },
		],
		budgetPositions: [
			{ trade_id: '1', stop_price: .0462, risk_usd: .12, book: 'short' },
			{ trade_id: '2', stop_price: null },
		],
		prices: { DOGE: .044 },
	});
	const positions = screen.getByTestId('live-positions');
	expect(positions).toHaveTextContent('1/3 priced');
	const doge = within(screen.getByRole('row', { name: /DOGE/ }));
	expect(doge.getByText('+$0.10')).toBeVisible();
	expect(doge.getByText('5.0% away')).toBeVisible();
	expect(doge.getByRole('link')).toHaveAttribute('href', '/live-trades?select=S10');
	expect(screen.getByRole('row', { name: /SOL/ })).toHaveTextContent('None');
	expect(screen.getByRole('row', { name: /BTC/ })).toHaveTextContent('Unknown');
	expect(screen.getByRole('link', { name: /Bot/ })).toHaveAttribute('href', '/bot-factory');
	await fireEvent.click(screen.getByRole('button', { name: 'More columns' }));
	expect(doge.getByText('$0.12')).toBeVisible();
});

function row(id: string, net: number): LiveFleetStrategy {
	return {
		strategy_id: id, symbol: 'BTC/USDT', display_name: 'Breakout ' + id, name: id, timeframe: '4h',
		state: 'watching', last_scan: null, live_since: null, open_trade_ids: [],
		blocked_entries: { count: 0, last_at: null, last_reason: null, top_reason: null, top_count: 0, window_days: 30 },
		trades: { closed: 2, failed: 0, wins: 1, losses: 1, win_rate: .5, last_trade_at: null, net_pnl_usd: net },
	};
}

it('keeps unmeasured strategy results last in both directions and exposes exit refusal details', async () => {
	const partial = row('S2', 200);
	partial.trades.measurement_status = 'partial';
	partial.trades.measured_count = partial.trades.incomplete_count = 1;
	partial.state = 'exit_blocked';
	partial.last_scan = { at: '2026-01-01', matched: true, executed: false, signal_type: 'sell', reason: 'Waiting for reconciliation' };
	render(LiveStrategiesTable, { strategies: [row('S1', 0), partial, row('S3', -10)] });
	const names = () => screen.getAllByRole('link', { name: /Breakout/ }).map(link => link.textContent?.trim());
	expect(names()[0]).toBe('Breakout S2');
	expect(screen.getByText('1 of 2 closes measured')).toBeVisible();
	expect(screen.queryByText('+$200.00')).toBeNull();
	await fireEvent.click(screen.getByText('Why the exit was refused'));
	expect(screen.getByText('Waiting for reconciliation')).toBeVisible();
	const sort = screen.getByLabelText('Sort live strategies');
	await fireEvent.change(sort, { target: { value: 'lowest' } });
	expect(names()).toEqual(['Breakout S3', 'Breakout S1', 'Breakout S2']);
	await fireEvent.change(sort, { target: { value: 'highest' } });
	expect(names()).toEqual(['Breakout S1', 'Breakout S3', 'Breakout S2']);
});
