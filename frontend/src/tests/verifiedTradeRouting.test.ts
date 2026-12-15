import { afterEach, expect, it, vi } from 'vitest';
import { forceCloseForvenTrade, getForvenOpenTrades } from '$lib/api/forven';

afterEach(() => {
	vi.unstubAllGlobals();
});

const master = 'hl:testnet:BTC:long:main:ed66ac1d77e8d8930ae5';
const book = 'hl:testnet:BTC:long:alpha:8c987096adce98f7084b';

it.each([master, book])('passes the selected wallet position %s through the typed client unchanged', async (id) => {
	const transport = vi.fn()
		.mockResolvedValueOnce(Response.json([
			{ id: master, asset: 'BTC', direction: 'long', book: 'main' },
			{ id: book, asset: 'BTC', direction: 'long', book: 'alpha' },
		]))
		.mockResolvedValueOnce(Response.json({ ok: true, trade_id: id, source: 'exchange' }));
	vi.stubGlobal('fetch', transport);
	const rows = await getForvenOpenTrades();
	expect(rows.map(row => row.id)).toEqual([master, book]);
	const selected = rows.find(row => row.id === id);
	if (!selected?.id) throw new Error('The selected wallet position is missing');
	const closed = await forceCloseForvenTrade(selected.id, 'Close the reviewed BTC position');
	expect(closed.trade_id).toBe(id);
	expect(transport).toHaveBeenCalledTimes(2);
	expect(String(transport.mock.calls[0][0])).toMatch(/\/forven\/trades\/open$/);
	const [url, init] = transport.mock.calls[1];
	expect(String(url).endsWith(`/forven/trades/${encodeURIComponent(id)}/force-close`)).toBe(true);
	expect(init.method).toBe('POST');
	expect(JSON.parse(init.body)).toEqual({ reason: 'Close the reviewed BTC position' });
});
