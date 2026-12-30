import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import type { LiveFleet } from '$lib/api/dashboard';
import DeskRiskPanel from '$lib/components/trading/desk/DeskRiskPanel.svelte';
import { journalNotice, type JournalRead } from '$lib/utils/tradingDesk/journal';

afterEach(cleanup);

it('keeps missing limits and margin distinct from measured zeros', async () => {
	const fleet = { capacity: { wallets: [{ wallet: 'long', sides: ['long'], capacity_usd: 300 }], conflicts: [] } } as unknown as LiveFleet;
	const props = { mode: 'live' as const, fleet, risk: { portfolio_budget_live: { available: true } } };
	const panel = render(DeskRiskPanel, { props });
	const risk = screen.getByTestId('desk-risk');
	expect(risk).toHaveTextContent('Some current limits are unavailable');
	expect(risk).toHaveTextContent('Unknown margin used of $300');
	expect(risk).toHaveTextContent('Positions without a stop: Unknown');
	expect(risk).not.toHaveTextContent(/2%|150%|200%/);
	await panel.rerender({ ...props, risk: { portfolio_budget_live: {
		available: true, per_book: { long: { margin_usd: 0 } }, stops_missing: 0, limits_pct: {
			live_hard_max_per_trade_risk_pct: 0, live_max_asset_exposure_pct: 123, live_max_group_exposure_pct: 154,
		},
	} } });
	expect(risk).toHaveTextContent('$0.00 margin used of $300');
	expect(risk).toHaveTextContent('Positions without a stop: 0');
	expect(risk).toHaveTextContent('0.00%');
	expect(risk).toHaveTextContent('123.00%');
	expect(risk).not.toHaveTextContent('limits are unavailable');
});

it('expires even a successful journal when the next response is overdue', () => {
	const at = Date.now();
	const read: JournalRead = { events: [], at, state: 'complete' };
	expect(journalNotice(read, at)).toBe('');
	expect(journalNotice(read, at + 120_001)).toContain('out of date');
});
