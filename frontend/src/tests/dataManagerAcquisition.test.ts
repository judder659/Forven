import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { fireEvent } from '@testing-library/svelte';
import { fixtureEstimate, fixtureIdentityResolve, fixtureImportPreview, fixtureTargets } from '$lib/api/dataManagerFixtures';
import type { DownloadRequestItem } from '$lib/api/dataManagerTypes';

const api = vi.hoisted(() => ({
	previewImport: vi.fn(), commitImport: vi.fn(), resolveIdentity: vi.fn(), getAcquireTargets: vi.fn(),
	startDownloads: vi.fn(), estimateDownloads: vi.fn(),
}));
const route = vi.hoisted(() => {
	const initial = { url: new URL('http://localhost/data/get?symbol=BTC-USDT&timeframe=4h&venue=canonical&streams=') };
	return { initial, subscribers: new Set<(page: typeof initial) => void>() };
});
vi.mock('$lib/api/dataManager', () => api);
vi.mock('$lib/stores/processTracker', () => ({ addToast: vi.fn() }));
vi.mock('$app/stores', () => ({
	page: {
		subscribe(callback: (page: typeof route.initial) => void) {
			callback(route.initial);
			route.subscribers.add(callback);
			return () => route.subscribers.delete(callback);
		},
	},
}));
import Import from '../routes/data/import/+page.svelte';
import Get from '../routes/data/get/+page.svelte';
import Presets from '../routes/data/setup/+page.svelte';

let target: HTMLDivElement;
let app: ReturnType<typeof mount>;
async function settle(ms = 0) {
	await tick();
	await vi.advanceTimersByTimeAsync(ms);
	await tick();
}
function button(name: string) {
	return [...target.querySelectorAll('button')].find(b => b.textContent?.trim().startsWith(name))!;
}
beforeEach(() => {
	vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
	vi.clearAllMocks();
	target = document.createElement('div');
	document.body.appendChild(target);
});
afterEach(async () => {
	await unmount(app);
	target.remove();
	vi.useRealTimers();
});

it('requires a successful check of the new time zone, even after a failed refresh', async () => {
	api.previewImport.mockResolvedValue(fixtureImportPreview('sample.csv', { symbol: 'XAU-USD', timeframe: '1h' }));
	app = mount(Import, { target });
	await fireEvent.change(target.querySelector('input[type=file]')!, { target: { files: [new File(['sample'], 'sample.csv')] } });
	await settle();
	await fireEvent.input(target.querySelector('[placeholder="e.g. XAU-USD"]')!, { target: { value: 'XAU-USD' } });
	await settle(500);
	expect(button('Import').disabled).toBe(false);
	api.previewImport.mockRejectedValueOnce(new Error('Time zone check failed'));
	const zone = target.querySelector('option[value="America/New_York"]')!.parentElement!;
	await fireEvent.change(zone, { target: { value: 'America/New_York' } });
	await settle();
	expect(button('Import').disabled).toBe(true);
	await settle(500);
	expect(target.textContent).toContain('Time zone check failed');
	expect(button('Import').disabled).toBe(true);
	expect(api.commitImport).not.toHaveBeenCalled();
	button('Retry file check').click();
	await settle();
	expect(button('Import').disabled).toBe(false);
	expect(api.previewImport.mock.calls.at(-1)?.[1].timezone).toBe('America/New_York');
});

it('disables review during edits, on mixed estimates, and on mismatched identities', async () => {
	api.resolveIdentity.mockResolvedValue(fixtureIdentityResolve('BTC-USDT'));
	api.getAcquireTargets.mockResolvedValue(fixtureTargets('BTC-USDT'));
	api.estimateDownloads.mockImplementation((items: DownloadRequestItem[]) => {
		const response = fixtureEstimate(items);
		if (items.length > 1) response.estimates[1].blocked = 'Conflict';
		return Promise.resolve(response);
	});
	app = mount(Get, { target });
	await settle(); await settle(500);
	expect(button('4h').getAttribute('aria-pressed')).toBe('true');
	expect(button('Review').disabled).toBe(false);
	button('1h').click(); await settle();
	expect(button('Review').disabled).toBe(true);
	await settle(500);
	expect(target.textContent).toContain('Conflict');
	expect(button('Review').disabled).toBe(true);
	api.estimateDownloads.mockResolvedValueOnce(fixtureEstimate([{ symbol: 'ETH-USDT', timeframe: '4h', venue: 'canonical', history: { mode: 'all' } }]));
	button('1h').click(); await settle(500);
	expect(button('Review').disabled).toBe(true);
	expect(target.textContent).toContain('differ from your choices');
	button('Retry').click(); await settle();
	expect(button('Review').disabled).toBe(false);
	button('Review').click(); await settle();
	api.startDownloads.mockRejectedValue(new Error('Intercepted'));
	button('Start 1 download').click(); await settle();
	expect(api.startDownloads).toHaveBeenCalledWith([{ symbol: 'BTC-USDT', timeframe: '4h', venue: 'canonical', history: { mode: 'all' } }]);
});

it('requires an explicit replacement when the requested venue is unavailable', async () => {
	api.resolveIdentity.mockResolvedValue(fixtureIdentityResolve('BTC-USDT'));
	const targets = fixtureTargets('BTC-USDT');
	targets.targets[0].listed = false;
	api.getAcquireTargets.mockResolvedValue(targets);
	api.estimateDownloads.mockImplementation((items: DownloadRequestItem[]) => Promise.resolve(fixtureEstimate(items)));
	app = mount(Get, { target });
	await settle(); await settle(500);
	expect(target.textContent).toContain('canonical is unavailable');
	expect(button('Review').disabled).toBe(true);
	expect(api.estimateDownloads).not.toHaveBeenCalled();
	target.querySelector<HTMLInputElement>('input[name=dm-venue][value="okx:perp"]')!.click();
	await settle(500);
	expect(button('Review').disabled).toBe(false);
	expect(api.estimateDownloads.mock.calls[0][0]).toEqual([
		{ symbol: 'BTC-USDT', timeframe: '4h', venue: 'okx:perp', history: { mode: 'all' } },
	]);
});

it('uses a new market link on the same route and ignores the previous estimate', async () => {
	api.resolveIdentity.mockImplementation(async (symbol) => fixtureIdentityResolve(symbol));
	api.getAcquireTargets.mockImplementation(async (symbol) => fixtureTargets(symbol));
	let finishOld!: () => void;
	api.estimateDownloads
		.mockImplementationOnce((items: DownloadRequestItem[]) => new Promise((resolve) => {
			finishOld = () => resolve(fixtureEstimate(items));
		}))
		.mockImplementation(async (items: DownloadRequestItem[]) => fixtureEstimate(items));
	app = mount(Get, { target });
	await settle();
	await settle(500);
	const next = { url: new URL('http://localhost/data/get?symbol=ETH-USDT&timeframe=1h&venue=canonical&streams=') };
	for (const callback of route.subscribers) callback(next);
	await settle();
	await settle(500);
	finishOld();
	await settle();
	expect(api.estimateDownloads.mock.calls[0][1].aborted).toBe(true);
	expect(button('1h').getAttribute('aria-pressed')).toBe('true');
	expect(button('4h').getAttribute('aria-pressed')).toBe('false');
	button('Review').click();
	await settle();
	api.startDownloads.mockRejectedValueOnce(new Error('Intercepted'));
	button('Start 1 download').click();
	await settle();
	expect(api.startDownloads).toHaveBeenCalledWith([
		{ symbol: 'ETH-USDT', timeframe: '1h', venue: 'canonical', history: { mode: 'all' } },
	]);
});

it('offers supplemental preset streams even when the estimated price candles are already stored', async () => {
	api.estimateDownloads.mockImplementation(async (items: DownloadRequestItem[]) => {
		const initial = fixtureEstimate(items);
		return {
			...initial, total_bytes: 0,
			estimates: initial.estimates.map((row) => ({ ...row, new_bars_estimate: 0 })),
		};
	});
	api.startDownloads.mockRejectedValueOnce(new Error('Intercepted'));
	app = mount(Presets, { target });
	await settle();
	button('Set up Starter').click();
	await settle();
	expect(api.startDownloads).toHaveBeenCalledWith(['BTC-USDT', 'ETH-USDT', 'SOL-USDT'].map((symbol) => ({
		symbol, timeframe: '1h', venue: 'canonical', history: { mode: 'all' }, streams: ['funding', 'oi'],
	})));
});
