import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import type { LiveFill, PaperSummary } from '$lib/api/dashboard';
import OpsFooter from '$lib/components/dashboard/OpsFooter.svelte';
import RecentFills from '$lib/components/dashboard/RecentFills.svelte';
import WalletCapacity from '$lib/components/dashboard/WalletCapacity.svelte';

afterEach(cleanup);

it('keeps measured zero distinct from unmeasured P&L, failed orders and expired filters', async () => {
	const trade: LiveFill = {
		id: 'a', strategy_id: 'S1', strategy_name: 'Momentum', asset: 'ETH', direction: 'long',
		status: 'CLOSED', opened_at: null, closed_at: '2026-10-19 10:00:00', net_pnl_usd: 0,
		measurement_status: 'complete', close_reason: 'take_profit', failure_reason: null,
	};
	const view = render(RecentFills, { fills: [
		trade,
		{ ...trade, id: 'b', measurement_status: 'partial', net_pnl_usd: 42 },
		{ ...trade, id: 'c', strategy_id: 'bot:alpha', strategy_name: null, status: 'FAILED', failure_reason: 'Order refused' },
	] });
	expect(screen.getByTestId('recent-fills')).toHaveTextContent('+$0.00');
	expect(screen.getByTestId('recent-fills')).toHaveTextContent('Unavailable');
	expect(screen.getByTestId('recent-fills')).not.toHaveTextContent('$42.00');
	await fireEvent.change(screen.getByRole('combobox'), { target: { value: 'FAILED' } });
	expect(screen.getAllByRole('listitem')).toHaveLength(1);
	expect(screen.getByText('Order refused')).toBeVisible();
	expect(screen.getByRole('link', { name: 'Bot' })).toHaveAttribute('href', '/bot-factory');
	await view.rerender({ fills: [trade] });
	expect(screen.getByRole('link', { name: 'Momentum' })).toHaveAttribute('href', '/lab/strategy/S1?returnTo=%2F');
});

it('does not draw usage from missing wallet data or present a netted wallet as over capacity', async () => {
	const view = render(WalletCapacity, {
		budget: {
			per_book: { main: { limit_usd: 100 } },
			per_asset: { ETH: { net_notional_usd: -30, limit_usd: 100 }, SOL: { limit_usd: 200 } },
		},
		capacity: {
			netting: true, cohort_size: 2, slice_usd: 100, capacity_scale: 1, margin_cap_pct: 80, conflicts: [],
			wallets: [{ wallet: 'main', sides: [], equity_usd: 120, capacity_usd: 100, worst_case_margin_usd: 150, over_capacity: true }],
		},
	});
	const panel = screen.getByTestId('wallet-capacity');
	expect(panel).toHaveTextContent('net short');
	expect(panel).toHaveTextContent('30.0%');
	expect(panel).not.toHaveTextContent('net long');
	expect(panel).not.toHaveTextContent('$0.00');
	expect(panel).not.toHaveTextContent('over the limit');
	await view.rerender({ budget: { available: false, per_book: { main: { margin_usd: 35 } } } });
	expect(panel).toHaveTextContent('Wallet capacity unavailable');
	expect(panel).not.toHaveTextContent('$35');
});

it('shows missing paper coverage and pipeline counts without a false win rate or healthy status', () => {
	const paper: PaperSummary = {
		include_deployed: false, timestamp: '', sessions: [],
		totals: {
			session_count: 1, open_count: 0, closed_count: 3, measurement_status: 'partial', measured_count: 1,
			incomplete_count: 2, realized_pnl_usd: null, win_rate_pct: 100, close_reasons: {},
		},
	};
	render(OpsFooter, { paper, healthUnreachable: true, funnel: [{ state: 'deployed', count: 6 }] });
	const panel = screen.getByTestId('ops-footer');
	expect(panel).toHaveTextContent('1 of 3 closes measured');
	expect(panel).not.toHaveTextContent('Win rate');
	expect(panel).toHaveTextContent('live 6');
	expect(panel).toHaveTextContent('Backend unreachable');
});
