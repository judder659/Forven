import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { watchReplay } from '$lib/api/botReplayWatch';
import type { BotConfig } from '$lib/api';

const api = vi.hoisted(() => ({
	getBotReplay: vi.fn(), listBotReplays: vi.fn(), startBotReplay: vi.fn(),
	getBotArena: vi.fn(), listBotArenas: vi.fn(), listBots: vi.fn(), startBotArena: vi.fn()
}));
vi.mock('$lib/api', () => api);
import Replay from '$lib/components/BotReplayPanel.svelte';
import Arena from '../routes/bot-factory/arena/+page.svelte';

const bot = { id: 'fixture-1', name: 'Grid', bot_type: 'grid', timeframe: '1h' } as BotConfig;
const partial = {
	id: 'R1', bot_id: bot.id, status: 'done',
	summary: {
		coverage_complete: false, coverage_warning: 'Incomplete 1h candles for BTC.',
		inputs_not_replayed: ['open_interest', 'ai_approval'], ai_calls: 0,
		fee_bps: 4.5, slippage_bps: 2, funding_usd: 0, funding_rate_bps_per_day: 0,
	}
};
let component: ReturnType<typeof mount> | undefined;

beforeEach(() => {
	vi.resetAllMocks();
	api.listBotReplays.mockResolvedValue([partial]);
	api.getBotReplay.mockResolvedValue(partial);
});
afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	document.body.replaceChildren();
	vi.useRealTimers();
});
function button(text: string) {
	const button = [...document.querySelectorAll('button')].find(b => b.textContent?.includes(text));
	if (!button) throw new Error(`Missing button ${text}`);
	return button;
}
async function renderReplay() {
	component = mount(Replay, { target: document.body, props: { bot } });
	await tick();
	await tick();
	await tick();
}

describe('Replay status reads', () => {
	it('cancels the old read and ignores its late completion, even if the transport ignores abort', async () => {
		vi.useFakeTimers();
		let finish!: (value: { id: string }) => void;
		const pending = new Promise<{ id: string }>(resolve => { finish = resolve; });
		const update = vi.fn(() => false);
		const failed = vi.fn();
		const read = vi.fn(async (id: string, _signal: AbortSignal) => id === 'old' ? pending : { id });
		const watch = watchReplay(read, update, failed);
		const first = watch.open('old');
		await watch.open('new');
		expect(read.mock.calls[0][1].aborted).toBe(true);
		finish({ id: 'old' });
		await first;
		expect(update.mock.calls).toEqual([[{ id: 'new' }]]);
		expect(failed).not.toHaveBeenCalled();
		expect(vi.getTimerCount()).toBe(0);
	});
	it('stops polling on unmount and rejects an unexpected report identifier', async () => {
		vi.useFakeTimers();
		const read = vi.fn(async (id: string) => ({ id: id === 'wrong' ? 'another' : id }));
		const update = vi.fn(() => true);
		const failed = vi.fn();
		const watch = watchReplay(read, update, failed);
		await watch.open('running');
		await vi.advanceTimersByTimeAsync(2000);
		watch.stop();
		await vi.advanceTimersByTimeAsync(4000);
		expect(read).toHaveBeenCalledTimes(2);
		await watch.open('wrong');
		expect(failed).toHaveBeenCalledWith(expect.stringContaining('could not be verified'));
		expect(update).toHaveBeenCalledTimes(2);
		expect(vi.getTimerCount()).toBe(0);
	});
});

describe('Bot Factory replay evidence', () => {
	it('opens the latest replay and distinguishes zero funding from absent data and missing inputs', async () => {
		await renderReplay();
		expect(document.body.textContent).toContain(partial.summary.coverage_warning);
		expect(document.body.textContent).toContain('Funding $0.00 at 0 bps/day');
		expect(document.body.textContent).toContain('AI provider charges are excluded');
		expect(document.body.textContent).toContain('open interest, AI approval');
		expect(document.querySelector('a[href="/data"]')).toBeTruthy();
		expect(api.startBotReplay).not.toHaveBeenCalled();
	});
	it('recovers a running replay after a lost POST acknowledgement without charging for another run', async () => {
		const running = { ...partial, status: 'running' };
		api.listBotReplays.mockResolvedValueOnce([]).mockResolvedValue([running]);
		api.getBotReplay.mockResolvedValue(running);
		api.startBotReplay.mockRejectedValue(new Error('Connection lost'));
		await renderReplay();
		button('Run replay').click();
		await vi.waitFor(() => expect(button('Replaying').disabled).toBe(true));
		expect(api.startBotReplay).toHaveBeenCalledTimes(1);
		expect(api.listBotReplays).toHaveBeenCalledTimes(2);
		expect(document.body.textContent).toContain('Check the run history');
	});
	it('refuses a report owned by another bot and retries the same read without starting work', async () => {
		api.getBotReplay.mockResolvedValueOnce({ ...partial, bot_id: 'different' });
		await renderReplay();
		expect(document.body.textContent).toContain('different bot');
		expect(button('Run replay').disabled).toBe(true);
		button('Retry').click();
		await tick(); await tick();
		expect(document.body.textContent).toContain(partial.summary.coverage_warning);
		expect(api.getBotReplay).toHaveBeenCalledTimes(2);
		expect(api.startBotReplay).not.toHaveBeenCalled();
	});
	it('blocks a duplicate start until history is readable and a running job has finished', async () => {
		api.listBotReplays.mockRejectedValueOnce(new Error('History unavailable.'));
		api.getBotReplay.mockResolvedValue({ ...partial, status: 'running' });
		await renderReplay();
		expect(button('Run replay').disabled).toBe(true);
		button('Retry history').click();
		await tick(); await tick(); await tick();
		expect(button('Replaying').disabled).toBe(true);
		expect(api.startBotReplay).not.toHaveBeenCalled();
	});
	it.each([
		[{ signal_ai_approval: true }, 'Signal replays omit AI approval'],
		[{ rule_params: { ai_approval: true } }, 'Signal replays omit AI approval'],
		[{ signal_ai_approval: null }, 'Check the saved signal rules'],
		[{}, 'Check the saved signal rules'],
		[{ signal_ai_approval: false }, ''],
	] as const)('previews the approval dependency before a signal comparison with %j', async (extra, warning) => {
		api.listBots.mockResolvedValue([{ ...bot, bot_type: 'signal', ...extra }]);
		api.listBotArenas.mockResolvedValue([]);
		component = mount(Arena, { target: document.body });
		await vi.waitFor(() => expect(document.querySelector('input[type=checkbox]')).toBeTruthy());
		document.querySelector<HTMLInputElement>('input[type=checkbox]')!.click();
		await tick();
		if (warning) expect(document.body.textContent).toContain(warning);
		else expect(document.body.textContent).not.toMatch(/omit AI approval|Check the saved signal rules/);
		expect(api.startBotArena).not.toHaveBeenCalled();
	});
	it('leaves an incomplete Arena result unranked, explaining missing coverage without a placeholder rank', async () => {
		api.listBots.mockResolvedValue([bot]);
		api.listBotArenas.mockResolvedValue([{ id: 'a', bot_count: 1 }]);
		api.getBotArena.mockResolvedValue({
			id: 'a', running: 0, rows: [{ bot_id: bot.id, name: bot.name, status: 'done', rank: null,
				unranked_reason: partial.summary.coverage_warning }]
		});
		component = mount(Arena, { target: document.body });
		await vi.waitFor(() => expect(document.body.textContent).toContain('Unranked'));
		expect(document.querySelector('tbody td')?.textContent?.trim()).toBe('Unranked');
		expect([...document.querySelectorAll('tbody td[data-label]')].map(cell => cell.getAttribute('data-label')))
			.toEqual(['Return', 'vs BTC hold', 'BTC hold', 'Max drawdown', 'Trades', 'Coins']);
		expect(document.body.textContent).toContain(partial.summary.coverage_warning);
		expect(document.body.textContent).not.toMatch(/undefined|null|NaN/);
		expect(api.startBotArena).not.toHaveBeenCalled();
	});
});
