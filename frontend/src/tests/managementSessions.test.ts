import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getAiDropzoneContext: vi.fn(),
	getAiDropzoneSession: vi.fn(),
	listAiDropzoneSessions: vi.fn(),
	createAiDropzoneSession: vi.fn(),
	closeAiDropzoneSession: vi.fn(),
	registerStrategyFile: vi.fn(),
	getRecentIntake: vi.fn(),
	getBacktestingRuns: vi.fn(),
	checkHealth: vi.fn(),
	setForvenAuthProvider: vi.fn(),
	pollForvenAuthProviderOAuth: vi.fn(),
	completeForvenAuthProviderOAuth: vi.fn(),
	startForvenAuthProviderOAuth: vi.fn(),
	cancelForvenAuthProviderOAuth: vi.fn(),
	runBacktest: vi.fn(),
}));

vi.mock('$lib/api', () => api);
vi.mock('$lib/api/core', () => ({ apiUrl: () => 'http://127.0.0.1:19111/proxy/api' }));
vi.mock('$lib/api/agent', () => ({ default: { runBacktest: api.runBacktest } }));
vi.mock('$lib/api/strategyGuard', () => ({ scanStrategy: vi.fn() }));
vi.mock('$lib/external-open', () => ({ openExternal: vi.fn().mockResolvedValue(true) }));

import AiDropzonePanel from '$lib/components/integrations/AiDropzonePanel.svelte';
import ProviderConnect from '$lib/components/agents/setup/ProviderConnect.svelte';
import type { ForvenAuthProviderStatus } from '$lib/api';

async function settle() {
	for (let i = 0; i < 8; i++) await tick();
}

let target: HTMLElement;
let app: ReturnType<typeof mount> | null = null;

function button(text: string): HTMLButtonElement {
	const found = [...target.querySelectorAll('button')].find((el) => el.textContent?.trim().startsWith(text));
	if (!found) throw new Error('Missing button ' + text);
	return found;
}

function input(field: HTMLInputElement | HTMLSelectElement, value: string) {
	field.value = value;
	field.dispatchEvent(new Event(field instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }));
}

beforeEach(() => {
	for (const mock of Object.values(api)) mock.mockReset();
	localStorage.clear();
	target = document.createElement('div');
	document.body.appendChild(target);
	vi.useFakeTimers();
	api.getAiDropzoneContext.mockResolvedValue({});
	api.checkHealth.mockResolvedValue({ status: 'ok' });
	api.getRecentIntake.mockResolvedValue({ strategies: [] });
	api.getBacktestingRuns.mockResolvedValue({ runs: [] });
	api.listAiDropzoneSessions.mockResolvedValue({ sessions: [{ id: 'a', status: 'active' }, { id: 'b', status: 'closed' }] });
});

afterEach(async () => {
	if (app) await unmount(app);
	app = null;
	target.remove();
	vi.useRealTimers();
});

describe('AI client setup', () => {
	it('uses the selected installation and never suggests credentials on the command line', async () => {
		app = mount(AiDropzonePanel, { target });
		await settle();
		button('Connect an MCP client').click();
		await settle();
		expect(target.textContent).toContain('http://127.0.0.1:19111/proxy');
		expect(target.textContent).not.toContain('your-operator-key');
		button('Connect over HTTP').click();
		await settle();
		expect(target.textContent).toContain('gate-report');
		expect(target.textContent).not.toContain('21 MCP tools');
	});

	it('prevents older sessions from replacing the active selection', async () => {
		let resolve!: (value: object) => void;
		api.getAiDropzoneSession.mockReturnValueOnce(new Promise((done) => { resolve = done; }))
			.mockResolvedValueOnce({ id: 'b', status: 'closed', objective: 'Second objective', runs: [], strategies: [] });
		app = mount(AiDropzonePanel, { target });
		await settle();
		const selector = target.querySelector('select')!;
		input(selector, 'a');
		await settle();
		input(selector, 'b');
		await settle();
		resolve({ id: 'a', status: 'active', objective: 'Old objective', runs: [], strategies: [] });
		await settle();
		expect(target.textContent).toContain('Second objective');
		expect(target.textContent).not.toContain('Old objective');
		expect(target.textContent).toContain('Choose an open session');
	});

	it('stops an initial refresh from creating a permanent timer after navigation', async () => {
		let ready!: () => void;
		api.checkHealth.mockReturnValueOnce(new Promise((resolve) => { ready = () => resolve({ status: 'ok' }); }));
		app = mount(AiDropzonePanel, { target });
		await tick();
		await unmount(app);
		app = null;
		ready();
		await settle();
		await vi.advanceTimersByTimeAsync(30_000);
		expect(api.checkHealth).toHaveBeenCalledTimes(1);
		expect(vi.getTimerCount()).toBe(0);
	});

	it('retries failed reads and shows rejected backtests as errors', async () => {
		api.getBacktestingRuns.mockRejectedValueOnce(new Error('Offline'));
		api.runBacktest.mockResolvedValue({ ok: false, error: 'Choose a dataset' });
		app = mount(AiDropzonePanel, { target });
		await settle();
		expect(target.textContent).toContain('Could not refresh recent activity');
		button('Retry').click();
		await settle();
		expect(target.textContent).not.toContain('Could not refresh');
		input(target.querySelector<HTMLInputElement>('input[placeholder^="strategy_id"]')!, 'S1');
		await settle();
		button('Run').click();
		await settle();
		expect(target.textContent).toContain('Choose a dataset');
		expect(target.textContent).not.toContain('Run submitted');
	});
});

describe('Provider credentials', () => {
	const provider = { provider: 'openai', supports_oauth: true } as ForvenAuthProviderStatus;

	it('keeps key failures private and reports a rejected connection', async () => {
		api.setForvenAuthProvider.mockRejectedValueOnce(new Error('rejected MOCK_VALUE')).mockResolvedValueOnce({ ok: false });
		app = mount(ProviderConnect, { target, props: { provider } });
		await settle();
		const field = target.querySelector('input')!;
		expect(field.type).toBe('password');
		input(field, 'MOCK_VALUE');
		for (const _ of [1, 2]) {
			target.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
			await settle();
			expect(target.textContent).not.toContain('MOCK_VALUE');
			expect(target.textContent).toContain('Could not verify');
		}
	});

	it('cancels a pending OAuth session and ignores a late polling error after unmount', async () => {
		let reject!: () => void;
		api.startForvenAuthProviderOAuth.mockResolvedValue({ state: 'a', flow: 'authorization_code', interval: 1 });
		api.pollForvenAuthProviderOAuth.mockReturnValueOnce(new Promise((_, fail) => { reject = () => fail(new Error('offline')); }));
		app = mount(ProviderConnect, { target, props: { provider, startWithOAuth: true } });
		await settle();
		expect(target.querySelector<HTMLInputElement>('[aria-label="Callback URL or code"]')?.type).toBe('password');
		await vi.advanceTimersByTimeAsync(1000);
		await unmount(app);
		app = null;
		reject();
		await settle();
		await vi.advanceTimersByTimeAsync(30_000);
		expect(api.cancelForvenAuthProviderOAuth).toHaveBeenCalledWith('openai', 'a');
		expect(api.pollForvenAuthProviderOAuth).toHaveBeenCalledTimes(1);
		expect(vi.getTimerCount()).toBe(0);
	});
});
