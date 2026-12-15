import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getBot: vi.fn(), updateBot: vi.fn(), createBot: vi.fn(), goPaperBot: vi.fn(), goLiveBot: vi.fn(),
	setBotWallet: vi.fn(), listWallets: vi.fn(), getSettings: vi.fn(), listFollowableStrategies: vi.fn(),
	getBotCostEstimate: vi.fn(), goto: vi.fn(), beforeNavigate: vi.fn(), addToast: vi.fn()
}));
vi.mock('$lib/api', () => api);
vi.mock('$lib/api/bot_factory', async original => ({ ...await original<typeof import('$lib/api/bot_factory')>(), ...api }));
vi.mock('$lib/stores/processTracker', () => api);
vi.mock('$lib/stores/forven', async () => ({
	forvenDashboard: (await import('svelte/store')).readable({ account: { network: 'testnet' } }),
}));
vi.mock('$app/navigation', () => api);
vi.mock('$app/stores', async () => ({
	page: (await import('svelte/store')).readable({ url: new URL('http://localhost/bot-factory/editor?id=saved') })
}));
import Editor from '../routes/bot-factory/editor/+page.svelte';

const armed = {
	id: 'saved', name: 'Saved bot', bot_type: 'ai', model: 'example:model', execution_mode: 'live',
	status: 'stopped', run_id: null, pid: null, live_wallet: null, session_hours: null, stop_loss_pct: 2,
};
const paper = { ...armed, execution_mode: 'paper' };
let editor: ReturnType<typeof mount>;

beforeEach(() => {
	vi.resetAllMocks();
	api.getBot.mockResolvedValue(armed);
	api.goPaperBot.mockResolvedValue(paper);
	api.updateBot.mockResolvedValue(paper);
	api.goto.mockResolvedValue(undefined);
	api.listWallets.mockResolvedValue({ registered: [] });
	api.getSettings.mockResolvedValue({ agent_model_keys: [] });
	api.listFollowableStrategies.mockResolvedValue([]);
	api.getBotCostEstimate.mockResolvedValue(null);
});
afterEach(async () => {
	await unmount(editor);
	document.body.replaceChildren();
});
function button(label: string) {
	const button = [...document.querySelectorAll('button')].find(b => b.textContent?.trim() === label);
	if (!button) throw new Error('Missing button ' + label);
	return button;
}
async function open() {
	editor = mount(Editor, { target: document.body });
	await vi.waitFor(() => expect(document.querySelector<HTMLInputElement>('#name')?.value).toBe(armed.name));
}
async function rename() {
	const input = document.querySelector<HTMLInputElement>('#name')!;
	input.value = 'Revised';
	input.dispatchEvent(new Event('input', { bubbles: true }));
	await tick();
}
async function disarm() {
	button('Paper').click();
	await tick();
	button('Disarm and save').click();
}

describe('Bot editor mode and saved configuration', () => {
	it('disarms with no configuration write when only mode changed', async () => {
		api.getBot.mockResolvedValueOnce(armed).mockResolvedValueOnce(armed).mockResolvedValue(paper);
		await open();
		expect(button('Save Changes').disabled).toBe(true);
		await disarm();
		await vi.waitFor(() => expect(api.goto).toHaveBeenCalledWith('/bot-factory'));
		expect(api.goPaperBot).toHaveBeenCalledExactlyOnceWith(armed.id);
		expect(api.updateBot).not.toHaveBeenCalled();
		expect(api.setBotWallet).not.toHaveBeenCalled();
	});
	it('requires a confirmed paper read before writing only changed fields', async () => {
		api.getBot.mockResolvedValueOnce(armed).mockResolvedValueOnce(armed).mockResolvedValue(paper);
		await open();
		await rename();
		await disarm();
		await vi.waitFor(() => expect(api.updateBot).toHaveBeenCalledExactlyOnceWith(armed.id, { name: 'Revised' }));
		expect(api.goPaperBot.mock.invocationCallOrder[0]).toBeLessThan(api.getBot.mock.invocationCallOrder[2]);
		expect(api.getBot.mock.invocationCallOrder[2]).toBeLessThan(api.updateBot.mock.invocationCallOrder[0]);
	});
	it('never writes an edit after unconfirmed disarming', async () => {
		await open();
		await rename();
		await disarm();
		await vi.waitFor(() => expect(document.body.textContent).toContain('Paper mode could not be verified'));
		expect(api.updateBot).not.toHaveBeenCalled();
		expect(api.goto).not.toHaveBeenCalled();
	});
	it('refuses a same-timestamp change in saved risk settings', async () => {
		api.getBot.mockResolvedValueOnce(paper).mockResolvedValue({ ...paper, max_position_pct: 1 });
		await open();
		await rename();
		button('Save Changes').click();
		await vi.waitFor(() => expect(document.body.textContent).toContain('changed in another session'));
		expect(api.updateBot).not.toHaveBeenCalled();
	});
	it('does not silently include an unsaved draft in the arming review', async () => {
		api.getBot.mockResolvedValue(paper);
		await open();
		await rename();
		button('Testnet').click();
		await tick();
		expect(document.body.textContent).toContain('Save these settings on paper');
		expect(api.updateBot).not.toHaveBeenCalled();
		expect(api.goLiveBot).not.toHaveBeenCalled();
	});
});
