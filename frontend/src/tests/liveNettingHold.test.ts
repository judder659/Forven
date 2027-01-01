import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import LiveNettingPanel from '$lib/components/risk/LiveNettingPanel.svelte';
import DeskSlots from '$lib/components/trading/desk/DeskSlots.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async (original) => ({
	...(await original<typeof import('$lib/api/core')>()), fetchApi: request
}));

afterEach(() => {
	cleanup();
	request.mockReset();
	vi.useRealTimers();
});

const status = (size: number) => ({
	enabled: true, active: true, books_on: false, coins: [],
	settings: { live_netting_slots_override: size, live_netting_slot_coverage_pct: 95 },
	slots: { slots: size, in_use: 1, slot_usd: 100 },
});

it.each(['risk', 'desk'])('treats a partial netting response as unavailable on %s', async surface => {
	request.mockResolvedValueOnce({ ...status(8), error: 'Local ledger unavailable' });
	const panel = surface === 'risk' ? render(LiveNettingPanel) : render(DeskSlots);
	await panel.findByText(/Local ledger unavailable|Slots could not be read/);
	expect(panel.container).not.toHaveTextContent(/No live position/);
	expect(panel.queryByRole('button', { name: 'Turn off' })).toBeNull();
});

it('does not call an unswept coin a match', async () => {
	request.mockResolvedValueOnce({ ...status(8), coins: [{
		coin: 'ETH', book_units: 1, exchange_units: null, long_units: 1, short_units: 0, trades: [],
	}] });
	const panel = render(LiveNettingPanel);
	const row = (await panel.findByText('ETH')).closest('tr');
	expect(row).toHaveTextContent('checking');
	expect(row).not.toHaveTextContent('matches');
});

it('keeps an explicit automatic slot draft across polls', async () => {
	vi.useFakeTimers();
	request.mockResolvedValue(status(8));
	const panel = render(LiveNettingPanel);
	await vi.advanceTimersByTimeAsync(0);
	const input = panel.getByPlaceholderText('auto');
	await fireEvent.input(input, { target: { value: '' } });
	await vi.advanceTimersByTimeAsync(20_000);
	expect(input).toHaveValue('');
});

it('keeps the saved slot count over a late poll', async () => {
	vi.useFakeTimers();
	let finish!: (next: ReturnType<typeof status>) => void;
	request.mockResolvedValueOnce(status(8))
		.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
		.mockResolvedValueOnce(status(12));
	const panel = render(LiveNettingPanel);
	await vi.advanceTimersByTimeAsync(0);
	const input = panel.getByPlaceholderText('auto');
	await fireEvent.input(input, { target: { value: '12' } });
	await vi.advanceTimersByTimeAsync(20_000);
	await fireEvent.click(panel.getByRole('button', { name: 'Save' }));
	expect(panel.container).toHaveTextContent('1 of 12');
	finish(status(8));
	await vi.advanceTimersByTimeAsync(0);
	expect(panel.container).toHaveTextContent('1 of 12');
	expect(request).toHaveBeenCalledTimes(3);
});

it.each(['desk', 'risk'])('accepts a slow status read on %s before starting another poll', async surface => {
	vi.useFakeTimers();
	let finish!: (next: ReturnType<typeof status>) => void;
	request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
	const panel = surface === 'risk' ? render(LiveNettingPanel) : render(DeskSlots);
	await vi.advanceTimersByTimeAsync(21_000);
	finish(status(8));
	await vi.advanceTimersByTimeAsync(0);
	expect(panel.container).toHaveTextContent('of 8');
	expect(request).toHaveBeenCalledOnce();
});

it.each(['desk', 'risk'])('drops the previous netting read and recovers after access loss on %s', async surface => {
	vi.useFakeTimers();
	request.mockResolvedValueOnce(status(8)).mockRejectedValueOnce(new Error('Access lost')).mockResolvedValueOnce(status(12));
	const panel = surface === 'risk' ? render(LiveNettingPanel) : render(DeskSlots);
	await vi.advanceTimersByTimeAsync(0);
	expect(panel.container).toHaveTextContent('of 8');
	await vi.advanceTimersByTimeAsync(20_000);
	expect(panel.container).not.toHaveTextContent('of 8');
	expect(panel.queryByRole('button', { name: 'Turn off' })).toBeNull();
	await vi.advanceTimersByTimeAsync(20_000);
	expect(panel.container).toHaveTextContent('of 12');
});

it('requires fresh status and a new confirmation after an unconfirmed netting change', async () => {
	vi.useFakeTimers();
	request.mockResolvedValueOnce(status(8)).mockResolvedValueOnce(status(8))
		.mockResolvedValueOnce(status(12));
	const panel = render(LiveNettingPanel);
	await vi.advanceTimersByTimeAsync(0);
	await fireEvent.click(panel.getByRole('button', { name: 'Turn off' }));
	await fireEvent.input(panel.getByPlaceholderText('ONE PER COIN'), { target: { value: 'ONE PER COIN' } });
	await fireEvent.click(panel.getByRole('button', { name: 'Turn off' }));
	await vi.advanceTimersByTimeAsync(0);
	expect(panel.getByRole('alert')).toHaveTextContent('change unconfirmed');
	expect(panel.queryByRole('button', { name: 'Turn off' })).toBeNull();
	expect(panel.container).not.toHaveTextContent('1 of 8');
	await fireEvent.click(panel.getByRole('button', { name: 'Retry' }));
	await vi.advanceTimersByTimeAsync(0);
	expect(panel.container).toHaveTextContent('1 of 12');
	await fireEvent.click(panel.getByRole('button', { name: 'Turn off' }));
	expect(panel.getByPlaceholderText('ONE PER COIN')).toHaveValue('');
	expect(request.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(1);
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
	expect(panel.queryByTestId('live-entry-holds')).toBeNull();
	expect(request).toHaveBeenCalledTimes(1);
});

it.each(['desk', 'risk'])('shows the dated hold list separately from free capacity on %s', async (surface) => {
	request.mockResolvedValueOnce({
		enabled: true, active: true, books_on: false, coins: [],
		settings: { live_netting_slots_override: 0, live_netting_slot_coverage_pct: 95 },
		slots: { slots: 22, in_use: 0.25, slot_usd: 100, cohort_size: 70 },
		entry_holds: {
			scanned_at: '2026-12-17T18:27:03+00:00', stale: true, cohort_size: 70,
			strategies: [
				{ strategy_id: 'S01234', engine_changed: true, has_position: true },
				{ strategy_id: 'S01235', engine_changed: false, has_position: false },
				{ strategy_id: 'S01236', engine_changed: false, has_position: false, protective_stop_missing: true },
			],
		},
	});
	const panel = surface === 'desk' ? render(DeskSlots) : render(LiveNettingPanel);
	const holds = await panel.findByTestId('live-entry-holds');
	expect(holds.textContent).toContain('The last scan blocked new entries for 3 of 70 strategies');
	expect(holds.textContent).toContain('1 needed revalidation');
	expect(holds.textContent).toContain('after the next execution scan finishes');
	expect(holds.textContent).toContain('1 strategy needs a validated protective stop price');
	expect(holds.textContent).toContain('over 20 minutes old');
	expect(holds.textContent).toContain('2026-12-17 18:27 UTC');
	holds.querySelector('summary')?.click();
	expect(holds.querySelector('li')?.textContent).toContain('Open position');
	expect(holds.querySelector('a')?.getAttribute('href')).toBe('/lab/strategy/S01234#probation');
	expect(holds.querySelectorAll('a')).toHaveLength(3);
	expect(holds.querySelectorAll('li')[2].textContent).toContain('Missing protective stop price');
	expect(holds.querySelectorAll('li')[1].textContent).toContain('Review entry restriction');
	expect(request).toHaveBeenCalledExactlyOnceWith('/api/live/netting');
});
