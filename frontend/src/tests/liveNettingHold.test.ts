import { cleanup, render } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import LiveNettingPanel from '$lib/components/risk/LiveNettingPanel.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async (original) => ({
	...(await original<typeof import('$lib/api/core')>()), fetchApi: request
}));

afterEach(() => {
	cleanup();
	request.mockReset();
});

it.each([0, 0.5])('shows the stop evidence and safe next step for a position of %s', async (held) => {
	const note = 'The stop is no longer resting. Verify the original wallet and complete fill history in Live netting.';
	request.mockResolvedValueOnce({
		enabled: true, active: true, books_on: false, slots: null,
		settings: { live_netting_slots_override: 0 },
		coins: [{
			coin: 'SOL', book_units: 1, exchange_units: held, long_units: 1, short_units: 0, trades: [],
			mismatch: { confirmed: true, book_units: 1, exchange_units: held, note }
		}]
	});
	const panel = render(LiveNettingPanel);
	const guidance = await panel.findByTestId('netting-mismatch-note-SOL');
	expect(guidance.textContent).toContain(note);
	expect(guidance.textContent).toContain('Check now');
	expect(guidance.textContent?.includes('current price')).toBe(held === 0);
	expect(request).toHaveBeenCalledExactlyOnceWith('/api/live/netting');
});

it('distinguishes the current slots from the other-market comparison', async () => {
	request.mockResolvedValueOnce({
		enabled: true, active: true, books_on: false,
		settings: { live_netting_slots_override: 0, live_netting_slot_coverage_pct: 95 },
		coins: [],
		slots: {
			slots: 22, in_use: 1.75, slot_usd: 100, slots_wanted: 22, slots_capital_cap: 25,
			history_review: { intervals: 686, live_intervals: 88, other_market_paper: 378, without_other_markets: 9 },
		},
	});
	const panel = render(LiveNettingPanel);
	const text = (await panel.findByTestId('slot-history-review')).textContent;
	expect(text).toContain('378');
	expect(text).toContain('9 slots');
	expect(text).toContain('leaves sizing unchanged');
	expect(panel.container.textContent).toContain('1.75 of 22');
	expect(request).toHaveBeenCalledTimes(1);
});
