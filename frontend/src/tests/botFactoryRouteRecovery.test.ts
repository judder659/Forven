import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import type { ForvenDashboardResponse } from '$lib/api';
import { forvenDashboard } from '$lib/stores/forven';
import Roster from '../routes/bot-factory/+page.svelte';
import Detail from '../routes/bot-factory/[id]/+page.svelte';
import Arena from '../routes/bot-factory/arena/+page.svelte';
import BotReplayPanel from '../lib/components/BotReplayPanel.svelte';
import BotMemoryPanel from '../lib/components/BotMemoryPanel.svelte';

const api = vi.hoisted(() => ({
	listBots: vi.fn(), listTemplates: vi.fn(), getBotFleet: vi.fn(), stopBot: vi.fn(),
	getBot: vi.fn(), getBotTrades: vi.fn(), getBotDecisions: vi.fn(), getBotVersions: vi.fn(),
	getBotPositions: vi.fn(), getBotStats: vi.fn(), getBotPerformance: vi.fn(), getBotChart: vi.fn(),
	getBotArena: vi.fn(), listBotArenas: vi.fn(), startBotArena: vi.fn(),
	getBotReplay: vi.fn(), listBotReplays: vi.fn(), startBotReplay: vi.fn(), getBotMemory: vi.fn(),
}));
vi.mock('$lib/api', () => api);
vi.mock('$lib/api/bot_factory', async (importOriginal) => ({
	...await importOriginal<typeof import('$lib/api/bot_factory')>(), getBotMemory: api.getBotMemory,
}));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/stores', async () => ({
	page: (await import('svelte/store')).readable({ params: { id: 'bot-1' } }),
}));
vi.mock('$lib/utils/realtime', () => ({ createRealtimeRefresh: () => ({ start: vi.fn(), stop: vi.fn() }) }));

const runningBot = { id: 'bot-1', name: 'Example Bot', bot_type: 'grid', execution_mode: 'live', pid: 987, status: 'stopped', open_positions: 0 };
const setNetwork = (network: string) => forvenDashboard.set({ ...get(forvenDashboard), account: { network } } as ForvenDashboardResponse);

beforeEach(() => {
	vi.resetAllMocks();
	setNetwork('testnet');
	api.listBots.mockResolvedValue([runningBot]);
	api.getBotFleet.mockResolvedValue({ bots: [], benchmark_symbol: 'BTC/USDT' });
	api.listTemplates.mockResolvedValue([]);
	api.getBot.mockResolvedValue(runningBot);
	api.getBotTrades.mockResolvedValue([]);
	api.getBotDecisions.mockResolvedValue([]);
	api.getBotVersions.mockResolvedValue([]);
	api.getBotPositions.mockResolvedValue(null);
	api.getBotStats.mockResolvedValue(null);
	api.getBotPerformance.mockResolvedValue(null);
	api.getBotChart.mockResolvedValue(null);
});
afterEach(() => {
	cleanup();
	sessionStorage.clear();
});

it('keeps the bot roster usable when templates are temporarily unavailable', async () => {
	api.listTemplates.mockRejectedValue(new Error('Templates offline'));
	render(Roster);
	expect(await screen.findByRole('link', { name: runningBot.name })).toBeVisible();
});

it('keeps the bot and its stop review available when a history endpoint fails', async () => {
	api.getBotDecisions.mockRejectedValueOnce(new Error('Activity offline'));
	render(Detail);
	expect(await screen.findByRole('heading', { name: runningBot.name })).toBeVisible();
	await fireEvent.click(screen.getByRole('button', { name: 'Activity' }));
	expect(screen.getByRole('alert')).toHaveTextContent('Bot activity is unavailable');
	await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
	expect(screen.getByRole('button', { name: /^Confirm/ })).toBeEnabled();
	expect(api.stopBot).not.toHaveBeenCalled();
});

it.each([{ route: 'roster', view: Roster }, { route: 'detail', view: Detail }])(
	'$route offers Stop for a worker and invalidates confirmation on a network change', async ({ view }) => {
		render(view);
		await fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
		expect(screen.getByRole('button', { name: /^Confirm/ })).toBeEnabled();
		setNetwork('mainnet');
		await tick();
		expect(screen.queryByRole('button', { name: /^Confirm/ })).toBeNull();
		expect(screen.getByRole('button', { name: 'Stop' })).toBeEnabled();
		expect(api.stopBot).not.toHaveBeenCalled();
	},
);

it('checks the newest Arena before allowing a historical result to take over', async () => {
	const latest = { id: 'recent', window_start: '2026-10-01', window_end: '2026-10-02', bots: 2, created_at: '2026-10-02' };
	const earlier = { ...latest, id: 'earlier', window_start: '2026-09-01', window_end: '2026-09-02' };
	api.listBotArenas.mockResolvedValue([latest, earlier]);
	let finish!: (result: unknown) => void;
	api.getBotArena.mockReturnValue(new Promise(resolve => { finish = resolve; }));
	render(Arena);
	const historical = await screen.findByRole('button', { name: /2026-09-01/ });
	expect(historical).toBeDisabled();
	await fireEvent.click(historical);
	expect(api.getBotArena).toHaveBeenCalledExactlyOnceWith(latest.id, expect.any(AbortSignal));
	finish({ ...latest, rows: [], running: 1 });
	await screen.findByText('1 still replaying…');
	expect(historical).toBeDisabled();
});

it('opens an older active Arena before allowing another potentially paid run', async () => {
	const latest = { id: 'recent', window_start: '2026-10-01', window_end: '2026-10-02', bots: 2, created_at: '2026-10-02', running: 0 };
	const earlier = { ...latest, id: 'earlier', window_start: '2026-09-01', running: 1 };
	api.listBots.mockResolvedValue([runningBot, { ...runningBot, id: 'bot-2', name: 'Another Bot' }]);
	api.listBotArenas.mockResolvedValue([latest, earlier]);
	api.getBotArena.mockImplementation(async (id) => ({ ...(id === latest.id ? latest : earlier), rows: [] }));
	render(Arena);
	await screen.findByRole('checkbox', { name: /Example Bot/ });
	await fireEvent.click(screen.getByRole('checkbox', { name: /Example Bot/ }));
	await fireEvent.click(screen.getByRole('checkbox', { name: /Another Bot/ }));
	expect(api.getBotArena).toHaveBeenCalledWith(earlier.id, expect.any(AbortSignal));
	expect(screen.getByRole('button', { name: /Run arena/ })).toBeDisabled();
});

it('follows the other active replay when the initially selected replay has completed', async () => {
	const first = { id: 'rp-first', bot_id: runningBot.id, status: 'running' };
	const second = { id: 'rp-second', bot_id: runningBot.id, status: 'running' };
	api.listBotReplays.mockResolvedValueOnce([first, second]).mockResolvedValue([{ ...first, status: 'done' }, second]);
	api.getBotReplay.mockImplementation(async (id) => id === first.id ? { ...first, status: 'done' } : second);
	render(BotReplayPanel, { bot: runningBot as never });
	await waitFor(() => expect(api.getBotReplay).toHaveBeenCalledWith(second.id, expect.any(AbortSignal)));
	expect(screen.getByRole('button', { name: 'Replaying…' })).toBeDisabled();
});

it('retries the first memory read before allowing a search to report no matches', async () => {
	api.getBotMemory.mockRejectedValueOnce(new Error('Legacy store unavailable')).mockResolvedValue([]);
	render(BotMemoryPanel, { botId: runningBot.id });
	await screen.findByRole('alert');
	expect(screen.getByRole('button', { name: 'Search' })).toBeDisabled();
	await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
	await screen.findByText(/No memories yet/);
	expect(api.getBotMemory).toHaveBeenNthCalledWith(2, runningBot.id, 50, '', expect.any(AbortSignal));
	const field = screen.getByRole('searchbox');
	await fireEvent.input(field, { target: { value: 'note' } });
	await fireEvent.click(screen.getByRole('button', { name: 'Search' }));
	await screen.findByText(/No notes match/);
	expect(api.getBotMemory).toHaveBeenNthCalledWith(3, runningBot.id, 50, 'note', expect.any(AbortSignal));
});
