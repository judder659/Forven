import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BotConfig, BotLiveGate } from '$lib/api/bot_factory';
import type { WalletsSnapshot } from '$lib/api/wallets';

const api = vi.hoisted(() => ({
	getBot: vi.fn(), getBotLiveGate: vi.fn(), goLiveBot: vi.fn(), goPaperBot: vi.fn(), startBot: vi.fn(),
	getForvenDashboard: vi.fn(), getForvenRisk: vi.fn(), getSettings: vi.fn(),
	listWallets: vi.fn(), accountPolicy: vi.fn(), fetchApi: vi.fn(),
}));

vi.mock('$lib/api/bot_factory', async (original) => ({ ...await original<typeof import('$lib/api/bot_factory')>(), ...api }));
vi.mock('$lib/api/core', () => api);
vi.mock('$lib/api/forven', () => api);
vi.mock('$lib/api/wallets', () => api);
vi.mock('$lib/utils/tradingDesk/gates', () => api);

import { armReviewedBot, botEdits, disarmBot, gatePassed, startReviewedBot, stopReceipt, walletRoute } from '$lib/api/botExecution';
import { getBotMemory, updateBot } from '$lib/api/bot_factory';

const bot = {
	id: 'B_test', updated_at: '2026-01-01', stop_loss_pct: 2, bot_type: 'ai', execution_mode: 'paper',
	runtime_status: 'stopped', status: 'stopped', pid: null, run_id: null, live_wallet: 'research',
} as BotConfig;
const gate = { bot_id: bot.id, passed: true, checks: [{ key: 'replay', ok: true }] } as BotLiveGate;
const wallets = { registered: [{ label: 'research', address: 'registered' }] } as WalletsSnapshot;
const review = {
	bot, cap: '123.45', phrase: 'GO LIVE', wallet: 'research', route: 'registered',
	account: 'first', network: 'testnet' as const,
};

beforeEach(() => {
	for (const mock of Object.values(api)) mock.mockReset();
	api.getBot.mockResolvedValue(bot);
	api.getForvenDashboard.mockResolvedValue({ account: { network: 'testnet', account_scope: 'first' } });
	api.getForvenRisk.mockResolvedValue({});
	api.getBotLiveGate.mockResolvedValue(gate);
	api.goLiveBot.mockResolvedValue({ ...bot, execution_mode: 'live' });
	api.goPaperBot.mockResolvedValue(bot);
	api.listWallets.mockResolvedValue(wallets);
	api.accountPolicy.mockReturnValue(true);
});
afterEach(() => { vi.restoreAllMocks(); });

describe('Bot execution review', () => {
	it.each(['go live', 'GO LIVE ', ' GO LIVE', 'GO  LIVE', 'Go Live'])('requires exact typed confirmation %j', async phrase => {
		await expect(armReviewedBot({ ...review, phrase }, () => true)).rejects.toThrow();
		expect(api.goLiveBot).not.toHaveBeenCalled();
	});

	it.each(['0', '-1', '', 'NaN', '0.001', '1.123', '1e2', 'Infinity', '123456789101112131415'])('rejects an invalid ceiling %j', async cap => {
		await expect(armReviewedBot({ ...review, cap }, () => true)).rejects.toThrow();
		expect(api.goLiveBot).not.toHaveBeenCalled();
	});

	it.each([
		{ bot_type: 'signal' }, { bot_type: 'dca' }, { bot_type: 'grid' }, { bot_type: 'unsupported' },
		{ status: 'running', runtime_status: 'running' }, { run_id: 'starting' }, { execution_mode: 'live' },
		{ stop_loss_pct: 0 }, { stop_loss_pct: null }, { stop_loss_pct: 100 }, { stop_loss_pct: NaN },
	])('does not arm an ineligible saved configuration %j', async change => {
		await expect(armReviewedBot({ ...review, bot: { ...bot, ...change } as BotConfig }, () => true)).rejects.toThrow();
		expect(api.goLiveBot).not.toHaveBeenCalled();
	});
	it('preserves the reviewed wallet and exact cap with no config write', async () => {
		await armReviewedBot(review, () => true);
		expect(api.goLiveBot).toHaveBeenCalledExactlyOnceWith(bot.id, 'GO LIVE', 123.45, 'research');
		expect(api.fetchApi).not.toHaveBeenCalled();
		expect(api.listWallets).toHaveBeenCalledWith(true);
	});
	it('compares the paper roster against detail without assuming hidden fields are empty', async () => {
		const summary = { ...bot, max_position_pct: 5 };
		Reflect.deleteProperty(summary, 'stop_loss_pct');
		api.getBot.mockResolvedValue({ ...bot, max_position_pct: 5, strategy: 'private settings' });
		await startReviewedBot(summary, () => true, 'paper-roster');
		expect(api.startBot).toHaveBeenCalledExactlyOnceWith(bot.id);
		api.getBot.mockResolvedValue({ ...bot, max_position_pct: 6 });
		await expect(startReviewedBot(summary, () => true, 'paper-roster')).rejects.toThrow();
		expect(api.startBot).toHaveBeenCalledTimes(1);
	});
	it('checks gate ownership and individual results', () => {
		expect(gatePassed({ ...gate, bot_id: 'other' }, bot.id)).toBe(false);
		expect(gatePassed({ ...gate, checks: [] }, bot.id)).toBe(false);
		expect(gatePassed({ ...gate, checks: [{ ...gate.checks[0], ok: false }] }, bot.id)).toBe(false);
	});
	it.each(['disabled', 'scope', 'wallet', 'gate', 'draft', 'network', 'updated', 'mainnet'])('cancels a stale %s review', async reason => {
		const current = vi.fn().mockReturnValue(true);
		const data = { ...review, network: reason === 'mainnet' ? 'mainnet' as const : review.network };
		if (reason === 'disabled') api.accountPolicy.mockReturnValue(null);
		if (reason === 'scope') api.getForvenDashboard.mockResolvedValue({ account: { network: 'testnet', account_scope: 'other' } });
		if (reason === 'wallet') api.listWallets.mockResolvedValue({ registered: [{ label: 'research', address: 'replaced' }] });
		if (reason === 'gate') api.getBotLiveGate.mockResolvedValue({ ...gate, passed: false });
		if (reason === 'draft') current.mockReturnValueOnce(true).mockReturnValue(false);
		if (reason === 'network' || reason === 'mainnet') api.getForvenDashboard.mockResolvedValue({ account: { network: 'mainnet', account_scope: 'first' } });
		if (reason === 'updated') api.getBot.mockResolvedValue({ ...bot, updated_at: 'later' });
		if (reason === 'mainnet') api.getSettings.mockResolvedValue({ mainnet_armed: false });
		await expect(armReviewedBot(data, current)).rejects.toThrow();
		expect(api.goLiveBot).not.toHaveBeenCalled();
	});
	it('does not substitute the master for a missing named wallet', () => {
		expect(walletRoute({ ...wallets, master_wallet: 'master' }, 'removed')).toBeNull();
	});
	it('verifies the saved mode after disarming and rejects stale paper starts', async () => {
		api.getBot.mockResolvedValue({ ...bot, execution_mode: 'live' });
		await expect(disarmBot(bot.id)).rejects.toThrow(/Paper mode/);
		await expect(startReviewedBot(bot, () => true)).rejects.toThrow(/changed/);
		expect(api.startBot).not.toHaveBeenCalled();
		expect(api.fetchApi).not.toHaveBeenCalled();
	});
});

describe('Typed Bot Factory edits and reads', () => {
	it('skips unchanged values and preserves intentional clears and zero', async () => {
		const form = { name: 'Saved', data_sources: ['funding'], stop_loss_pct: 2, max_llm_cost_per_day: 10 };
		expect(botEdits(form, structuredClone(form))).toEqual({});
		const patch = botEdits(form, { ...form, stop_loss_pct: null, max_llm_cost_per_day: 0 });
		expect(patch).toEqual({ clear_fields: ['stop_loss_pct'], max_llm_cost_per_day: 0 });
		await updateBot(bot.id, patch);
		expect(api.fetchApi).toHaveBeenCalledWith('/bot-factory/bots/B_test', { method: 'PUT', body: JSON.stringify(patch) });
		expect(() => botEdits(form, { ...form, name: null })).toThrow(/required/);
	});
	it('sends bounded literal text and supports cancellation without accepting path segments', async () => {
		const { signal } = new AbortController();
		await getBotMemory('demo', 50, ' BTC & ETH ', signal);
		expect(api.fetchApi).toHaveBeenCalledWith('/bot-factory/bots/demo/memory?limit=50&q=BTC+%26+ETH', { signal });
		for (const key of ['.', '..', '..\\..', 'x/target', 'x?target=1']) {
			await expect(getBotMemory(key)).rejects.toThrow(/Invalid/);
		}
		expect(api.fetchApi).toHaveBeenCalledTimes(1);
	});
});

describe('Exchange close receipts', () => {
	it('distinguishes confirmed, pending and unknown position states even when the worker stopped', () => {
		const receipt = stopReceipt({ status: 'stopped', flattened: [
			{ state: 'pending' }, { state: 'closed' }, { state: 'failed' }, { state: 'noop' }
		] }, true);
		expect(receipt.tone).toBe('error');
		expect(receipt.message).toContain('1 closed, 1 awaiting exchange confirmation, 2 failed or unverified');
		expect(stopReceipt({ status: 'stopped', flattened: [{ state: 'pending' }] }, true).tone).toBe('warning');
		expect(stopReceipt({ status: 'stopped' }, true).tone).toBe('warning');
		expect(stopReceipt({ status: 'stopping' }, false).tone).toBe('error');
		expect(stopReceipt({ status: 'stopped', flattened: [] }, false).tone).toBe('success');
	});
});
