import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ProprPage from '../routes/propr/+page.svelte';
import { createProprReader } from '$lib/components/propr/proprReader';

const api = vi.hoisted(() => ({
	getProprStatus: vi.fn(), getProprOverview: vi.fn(), getProprMirror: vi.fn(), getProprPerformance: vi.fn(),
	closeProprPosition: vi.fn(), cancelProprOrder: vi.fn(), setProprApiKey: vi.fn(), clearProprApiKey: vi.fn(),
	runProprConnectionTest: vi.fn(), updateProprMirror: vi.fn(), tickProprMirror: vi.fn()
}));
vi.mock('$lib/api/propr', () => api);
vi.mock('$app/navigation', () => ({ beforeNavigate: vi.fn(), goto: vi.fn() }));

const local = { enabled: true, api_key_configured: true, background_scorecard: true, credential_revision: 'one', environment_key: false };
const overview = {
	status: { ...local, connected: true, account_type: 'paper', orders_allowed: true, closes_allowed: true,
		account_id: 'sample', account_value: 2000 },
	positions: [], orders: [], trades: [], attempts: [], challenges: [],
};
const mirror = {
	enabled: false, mode: 'manual', strategies: {}, candidates: [{ id: 'A', name: 'Trend', stage: 'paper' }],
	halt: { equity: 1120, starting_balance: 1000, day_start_equity: 1100, day: '2026-01-01', checked_at: '2026-01-01T00:05:00Z' },
	state: {}
};
const card = {
	generated_at: '2026-01-02T00:00:00Z', strategies: [], trades: [], inactive_roster: [],
	track_record: { strategies: [] }, ledger_errors: {}
};
function held<T>() {
	let resolve!: (value: T) => void;
	const promise = new Promise<T>(r => resolve = r);
	return { promise, resolve };
}
async function advance(ms = 0) {
	await vi.advanceTimersByTimeAsync(ms);
	await tick();
}
const button = (name: RegExp) => screen.getByRole('button', { name }) as HTMLButtonElement;

beforeEach(() => {
	vi.useFakeTimers();
	vi.setSystemTime(new Date('2026-01-02T00:00:00Z'));
	for (const mock of Object.values(api)) mock.mockReset();
	api.getProprStatus.mockResolvedValue(local);
	api.getProprMirror.mockResolvedValue(mirror);
	api.getProprOverview.mockResolvedValue(overview);
	api.getProprPerformance.mockResolvedValue(card);
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	vi.useRealTimers();
});

describe('Propr loading and safety', () => {
	it('shows the roster while two remote responses are outstanding, without duplicate work', async () => {
		const venue = held<typeof overview>(), stats = held<typeof card>();
		api.getProprOverview.mockReturnValue(venue.promise);
		api.getProprPerformance.mockReturnValue(stats.promise);
		render(ProprPage);
		await advance();
		await fireEvent.click(button(/^Strategy mirror/));
		expect(screen.getByRole('checkbox', { name: /Trend/ })).toBeTruthy();
		expect(button(/Enable mirror/).disabled).toBe(true);
		await advance(60_000);
		expect(api.getProprOverview).toHaveBeenCalledOnce();
		expect(api.getProprPerformance).toHaveBeenCalledOnce();
		venue.resolve(overview);
		await advance();
		expect(screen.getByText('Connected')).toBeTruthy();
		expect(screen.getByText('$2,000.00')).toBeTruthy();
		expect(screen.getByText('+$120.00')).toBeTruthy();
		expect(screen.queryByText('+$1,000.00')).toBeNull();
		expect(screen.getByText(/Last known mirror limits/)).toBeTruthy();
		stats.resolve(card);
		await advance();
		await fireEvent.click(button(/^Performance/));
		expect(screen.getByText(/No mirrored results/)).toBeTruthy();
	});

	it('only polls a pending scorecard and returns to the regular refresh cycle', async () => {
		api.getProprPerformance.mockResolvedValueOnce({ pending: true }).mockResolvedValueOnce({ ...card, refreshing: true });
		render(ProprPage);
		await advance(1_999);
		expect(api.getProprPerformance).toHaveBeenCalledExactlyOnceWith(false, expect.any(AbortSignal));
		expect(screen.getByText(/Building performance/)).toBeTruthy();
		await advance(1);
		expect(screen.getByText(/Refreshing results/)).toBeTruthy();
		await advance(3_999);
		expect(api.getProprPerformance).toHaveBeenCalledTimes(2);
		await advance(1);
		expect(screen.queryByText(/Refreshing results/)).toBeNull();
		await advance(23_999);
		expect(api.getProprPerformance).toHaveBeenCalledTimes(3);
		expect(api.getProprMirror).toHaveBeenCalledOnce();
		expect(api.getProprOverview).toHaveBeenCalledOnce();
		await advance(1);
		expect(api.getProprOverview).toHaveBeenCalledTimes(2);
	});

	it('does no venue or scorecard work for disabled or unconfigured installations', async () => {
		api.getProprStatus.mockResolvedValueOnce({ enabled: false }).mockResolvedValue({ ...local, api_key_configured: false });
		render(ProprPage);
		await advance();
		expect(screen.getByText(/integration is not enabled/)).toBeTruthy();
		expect(api.getProprMirror).not.toHaveBeenCalled();
		await advance(30_000);
		expect(screen.getByLabelText('API key')).toBeTruthy();
		expect(api.getProprMirror).toHaveBeenCalledOnce();
		expect(api.getProprOverview).not.toHaveBeenCalled();
		expect(api.getProprPerformance).not.toHaveBeenCalled();
	});

	it('keeps an older server from launching blocking scorecards', async () => {
		api.getProprStatus.mockResolvedValue({ ...local, background_scorecard: undefined });
		api.getProprMirror.mockResolvedValue({ ...mirror, mode: 'track_record' });
		render(ProprPage);
		await advance();
		await fireEvent.click(button(/^Strategy mirror/));
		await advance(60_000);
		expect(api.getProprPerformance).not.toHaveBeenCalled();
		expect(screen.getByText(/Restart Forven/)).toBeTruthy();
	});

	it('explains access failure, allows retry, and retains a locked draft through a later outage', async () => {
		api.getProprStatus.mockRejectedValueOnce(new Error('private failure'));
		render(ProprPage);
		await advance();
		expect(screen.queryByText(/private failure/)).toBeNull();
		expect(api.getProprOverview).not.toHaveBeenCalled();
		await fireEvent.click(button(/Retry access/));
		await advance();
		await fireEvent.click(button(/^Strategy mirror/));
		await fireEvent.click(screen.getByRole('checkbox', { name: /Trend/ }));
		api.getProprStatus.mockRejectedValueOnce(new Error());
		await advance(30_000);
		expect(button(/^Review roster/).disabled).toBe(true);
		await fireEvent.click(button(/Retry access/));
		await advance();
		expect((screen.getByRole('checkbox', { name: /Trend/ }) as HTMLInputElement).checked).toBe(true);
		expect(button(/^Review roster/).disabled).toBe(false);
		expect(api.updateProprMirror).not.toHaveBeenCalled();
	});

	it('locks stale permissions and retries only the failing section', async () => {
		render(ProprPage);
		await advance();
		await fireEvent.click(button(/^Strategy mirror/));
		expect(button(/Enable mirror/).disabled).toBe(false);
		api.getProprOverview.mockRejectedValueOnce(new Error('private details'));
		await advance(30_000);
		expect(button(/Enable mirror/).disabled).toBe(true);
		await fireEvent.click(button(/^Connection/));
		expect(screen.queryByText('Allowed')).toBeNull();
		await fireEvent.click(button(/Retry venue/));
		await advance();
		expect(screen.getAllByText('Allowed')).toHaveLength(2);
		expect(api.getProprOverview).toHaveBeenCalledTimes(3);
		expect(api.getProprPerformance).toHaveBeenCalledTimes(2);
		expect(api.getProprMirror).toHaveBeenCalledTimes(2);
	});

	it('loads forward evidence lazily even when the mirror arrives last, without mutating a shared response', async () => {
		const delayed = held<typeof mirror>();
		api.getProprMirror.mockReturnValue(delayed.promise);
		const reader = createProprReader();
		const stop = reader.start();
		try {
			await advance();
			reader.showRecords(true);
			delayed.resolve({ ...mirror, mode: 'track_record' });
			await advance();
			expect(api.getProprPerformance.mock.calls.map(([full]) => full)).toEqual([false, true]);
			expect(get(reader).performance.data?.track_record.included).toBe(true);
			expect(card.track_record).not.toHaveProperty('included');
			reader.showRecords(false);
			reader.showRecords(true);
			expect(api.getProprPerformance).toHaveBeenCalledTimes(2);
		} finally { stop(); }
	});

	it('discards a late reply after key rotation and aborts all work when leaving', async () => {
		const old = held<typeof overview>();
		api.getProprOverview.mockReturnValueOnce(old.promise);
		const reader = createProprReader();
		const stop = reader.start();
		await advance();
		const signal = api.getProprOverview.mock.calls[0][0];
		api.getProprStatus.mockResolvedValue({ ...local, credential_revision: 'two' });
		api.getProprOverview.mockResolvedValue({ ...overview, status: { ...overview.status, account_id: 'new' } });
		await advance(30_000);
		expect(signal.aborted).toBe(true);
		old.resolve(overview);
		await advance();
		expect(get(reader).overview.data?.status.account_id).toBe('new');
		api.getProprPerformance.mockImplementation(() => new Promise(() => {}));
		await advance(30_000);
		const final = api.getProprPerformance.mock.calls.at(-1)![1];
		stop();
		expect(final.aborted).toBe(true);
		await advance(60_000);
		expect(api.getProprStatus).toHaveBeenCalledTimes(3);
	});

	it('pauses polling while hidden and checks access on return', async () => {
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
		api.getProprPerformance.mockResolvedValue({ pending: true });
		render(ProprPage);
		await advance();
		hidden.mockReturnValue(true);
		document.dispatchEvent(new Event('visibilitychange'));
		await advance(90_000);
		expect(api.getProprPerformance).toHaveBeenCalledOnce();
		hidden.mockReturnValue(false);
		document.dispatchEvent(new Event('visibilitychange'));
		await advance();
		expect(api.getProprStatus).toHaveBeenCalledTimes(2);
		expect(api.getProprPerformance).toHaveBeenCalledTimes(2);
	});

	it('keeps unconfirmed entries, protection and unowned positions visible on every view', async () => {
		api.getProprMirror.mockResolvedValue({ ...mirror, unmanaged: { ETH: {} }, state: {
			t1: { asset: 'BTC', status: 'entry_unconfirmed' }, t2: { asset: 'XRP', status: 'close_failed' },
			t3: { asset: 'ADA', status: 'open', bracket_resize_pending: { remaining: 1 } }
		} });
		render(ProprPage);
		await advance();
		expect(screen.getByText(/Positions outside the mirror/)).toBeTruthy();
		expect(screen.getByText(/New mirror entries paused/)).toBeTruthy();
		expect(screen.getByText(/XRP · t2 · Exit unconfirmed/)).toBeTruthy();
		await fireEvent.click(button(/Review positions/));
		expect(screen.getByText(/ADA · t3 · Protection needs review/)).toBeTruthy();
		expect(api.tickProprMirror).not.toHaveBeenCalled();
	});
});
