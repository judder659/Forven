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
