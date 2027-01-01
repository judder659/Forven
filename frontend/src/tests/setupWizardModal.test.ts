import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount } from 'svelte';

const {
	getForvenAuthProvidersMock,
	reconcileAgentProvidersMock,
	testForvenAuthProviderMock,
	updateSettingsSectionMock,
	listWalletsMock,
	getCatalogMock,
	listJobsMock,
	getJobMock,
	startDownloadsMock,
	gotoMock,
} = vi.hoisted(() => ({
	getForvenAuthProvidersMock: vi.fn(),
	reconcileAgentProvidersMock: vi.fn(),
	testForvenAuthProviderMock: vi.fn(),
	updateSettingsSectionMock: vi.fn(),
	listWalletsMock: vi.fn(),
	getCatalogMock: vi.fn(),
	listJobsMock: vi.fn(),
	getJobMock: vi.fn(),
	startDownloadsMock: vi.fn(),
	gotoMock: vi.fn(),
}));

vi.mock('$app/navigation', () => ({
	goto: gotoMock,
}));

vi.mock('$lib/api', () => ({
	getForvenAuthProviders: getForvenAuthProvidersMock,
	reconcileAgentProviders: reconcileAgentProvidersMock,
	testForvenAuthProvider: testForvenAuthProviderMock,
	updateSettingsSection: updateSettingsSectionMock,
}));

vi.mock('$lib/api/backtesting', () => ({
	getManualBacktestDefaults: async () => ({
		holdout_cutoff: new Date(Date.now() - 173.5 * 86400000).toISOString(),
	}),
}));

vi.mock('$lib/api/wallets', () => ({
	listWallets: listWalletsMock,
}));

vi.mock('$lib/api/dataManager', () => ({
	getCatalog: getCatalogMock,
	listJobs: listJobsMock,
	getJob: getJobMock,
	startDownloads: startDownloadsMock,
}));

import SetupWizardModal from '../lib/components/wizard/SetupWizardModal.svelte';
import { wizardOpen, wizardStep } from '../lib/stores/setupWizard';

let target: HTMLElement;
let instance: ReturnType<typeof mount> | null = null;

afterEach(() => {
	if (instance) {
		unmount(instance);
		instance = null;
	}
	target?.remove();
});

beforeEach(() => {
	getForvenAuthProvidersMock.mockReset();
	reconcileAgentProvidersMock.mockReset();
	testForvenAuthProviderMock.mockReset();
	updateSettingsSectionMock.mockReset();
	listWalletsMock.mockReset();
	getCatalogMock.mockReset();
	listJobsMock.mockReset();
	getJobMock.mockReset();
	startDownloadsMock.mockReset();
	gotoMock.mockReset();

	getForvenAuthProvidersMock.mockResolvedValue({
		providers: [
			{ provider: 'openai', status: 'not_configured', configured: false, supports_oauth: true, requires_token: true },
			{ provider: 'anthropic', status: 'not_configured', configured: false, supports_oauth: false, requires_token: true },
			{ provider: 'gemini', status: 'not_configured', configured: false, supports_oauth: false, requires_token: true },
			{ provider: 'deepseek', status: 'not_configured', configured: false, supports_oauth: false, requires_token: true },
		],
	});
	reconcileAgentProvidersMock.mockResolvedValue({ updated: 1, provider: 'openai' });
	testForvenAuthProviderMock.mockResolvedValue({ ok: true, status: 'ok', message: 'Connected' });
	updateSettingsSectionMock.mockResolvedValue({ status: 'ok' });
	listWalletsMock.mockResolvedValue({
		testnet: true,
		master: { address: '0x1111111111111111111111111111111111111111', perp_usd: 1000, spot_usd: 0 },
		registered: [],
		book_wallets: [],
		discovered: [],
		discovery_error: null,
		books: { enabled: false, long_only: false, long_book_configured: false, short_book_configured: false, named_wallets: [], subaccount_volume_requirement_usd: 0, note: null },
		master_wallet: '0x1111111111111111111111111111111111111111',
		can_transfer: false,
	});
	getCatalogMock.mockResolvedValue({ generated_at: '', total: 0, rows: [], facets: { stream: {}, venue: {}, tier: {}, state: {}, asset_class: {}, timeframe: {} } });
	listJobsMock.mockResolvedValue({ total: 0, jobs: [] });
	startDownloadsMock.mockResolvedValue({
		jobs: [
			{
				id: 'job-1',
				kind: 'download',
				title: 'BTC/USDT 1h (canonical)',
				origin: 'user',
				status: 'running',
				lane: 'user',
				routine: false,
				params: {},
				series: [],
				progress: { done: 50, total: 100, unit: 'bars' },
				message: null,
				result: null,
				error: null,
				attempts: 1,
				parent_id: null,
				cancel_requested: false,
				retryable: false,
				created_at: '',
				started_at: '',
				finished_at: null,
				updated_at: '',
			},
		],
	});
	gotoMock.mockResolvedValue(undefined);

	wizardOpen.set(true);
	wizardStep.set(0);
	if (typeof window !== 'undefined') {
		window.localStorage.clear();
	}
});

async function flush(): Promise<void> {
	await Promise.resolve();
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

function mountWizard(props: Record<string, unknown> = { settings: {} }): void {
	target = document.createElement('div');
	document.body.appendChild(target);
	instance = mount(SetupWizardModal, { target, props });
}

describe('Wallet setup', () => {
	const wallet = '0x' + '1'.repeat(40);
	const button = (label: string) => [...target.querySelectorAll('button')].find(b => b.textContent?.trim().startsWith(label))!;
	const field = (id: string) => target.querySelector<HTMLInputElement>(id)!;
	const step = async (index: number) => { wizardStep.set(index); await flush(); };
	const fill = (selector: string, value: string) => {
		field(selector).value = value;
		field(selector).dispatchEvent(new Event('input', { bubbles: true }));
	};

	it.each([null, { address: wallet, perp_usd: null, spot_usd: null },
		{ address: '0x' + '2'.repeat(40), perp_usd: 10, spot_usd: 0 },
	])('does not present missing or mismatched balances as a verified connection (%j)', async master => {
		listWalletsMock.mockResolvedValue({ master, discovery_error: null, testnet: true });
		mountWizard({ settings: { hyperliquid_has_key: true, hyperliquid_wallet: wallet, hyperliquid_testnet: true } });
		await step(1);
		expect(target.textContent).toContain('Hyperliquid credentials saved');
		button('Test connection').click();
		await flush();
		expect(target.textContent).toContain('Wallet read not verified');
		expect(target.textContent).not.toContain('Connected to Hyperliquid');
	});

	it.each([
		{ hyperliquid_testnet: true, risk_effective: { on_mainnet: null } },
		{ hyperliquid_testnet: false, risk_effective: { on_mainnet: null } },
		{ hyperliquid_testnet: null, risk_effective: { on_mainnet: true } },
		{ hyperliquid_testnet: true, risk_effective: { on_mainnet: true } },
		{ hyperliquid_testnet: false, risk_effective: { on_mainnet: false } },
	])('keeps an unconfirmed saved wallet distinct from Testnet and Mainnet (%j)', async settings => {
		mountWizard({ settings: { ...settings, trading_mode: 'live', hyperliquid_has_key: true, hyperliquid_wallet: wallet } });
		await step(1);
		if (settings.risk_effective.on_mainnet === null) {
			expect(target.textContent).toContain('Network not confirmed');
			expect(button('Test connection')).toBeUndefined();
			expect(button('Update keys')).toBeUndefined();
			expect(target.querySelector('a[href*="/join/"]')).toBeNull();
		} else {
			const card = target.querySelector('[data-testid="hyperliquid-connected-card"]')!;
			expect(card.textContent).toContain('Network not confirmed');
			expect(button('Test connection').disabled).toBe(true);
		}
		button('Start with Paper').click();
		await flush();
		expect(target.textContent).toContain('Network not confirmed');
		expect(target.textContent).not.toContain('Testnet is configured');
		await step(4);
		expect(target.textContent).toContain('Network not confirmed');
		expect(target.textContent).not.toContain('Testnet · simulated orders');
		expect(target.textContent).not.toContain('Mainnet · real funds');
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(listWalletsMock).not.toHaveBeenCalled();
	});

	it('keeps an unconfirmed external wallet out of setup and lets the operator finish in Paper', async () => {
		mountWizard({ settings: { trading_mode: 'live', hyperliquid_testnet: true, risk_effective: { on_mainnet: null } } });
		await step(1);
		button('Connect Hyperliquid').click();
		await flush();
		expect(target.textContent).toContain('Network not confirmed');
		expect(target.querySelector('[data-testid="hyperliquid-guided-form"]')).toBeNull();
		expect(target.querySelector('[data-testid="trading-mode-hyperliquid"]')?.textContent).not.toMatch(/Testnet|Mainnet/);
		button('Start with Paper').click();
		await flush();
		expect(button('Continue with Paper Trading').disabled).toBe(false);
		await step(4);
		field('[data-testid="wizard-finish-btn"]').click();
		await flush();
		expect(updateSettingsSectionMock).toHaveBeenCalledExactlyOnceWith('ui', { setup_wizard_completed_at: expect.any(String) });
		expect(listWalletsMock).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="wizard-step-ready"]')).toBeNull();
	});

	it('does not switch a saved Mainnet wallet to Testnet when Mainnet is disabled', async () => {
		mountWizard({ settings: { hyperliquid_has_key: true, hyperliquid_wallet: wallet, hyperliquid_testnet: false, mainnet_armed: false } });
		await step(1);
		button('Update keys').click();
		await flush();
		expect(button('Testnet (Recommended)').getAttribute('aria-pressed')).toBe('false');
		expect(button('Mainnet')).toBeUndefined();
		target.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
		await flush();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(listWalletsMock).not.toHaveBeenCalled();
	});

	it('requires an explicit network before updating credentials on an unconfirmed wallet', async () => {
		mountWizard({ settings: { hyperliquid_has_key: true, hyperliquid_wallet: wallet, hyperliquid_testnet: null, mainnet_armed: true } });
		await step(1);
		button('Update keys').click();
		await flush();
		expect(button('Testnet (Recommended)').getAttribute('aria-pressed')).toBe('false');
		expect(button('Mainnet').getAttribute('aria-pressed')).toBe('false');
		const submit = () => target.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
		submit();
		await flush();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(listWalletsMock).not.toHaveBeenCalled();
		button('Testnet (Recommended)').click();
		await flush();
		submit();
		await flush();
		expect(updateSettingsSectionMock).toHaveBeenCalledWith('hyperliquid', { actual_wallet_address: wallet, use_testnet: true });
	});

	it.each([
		{ saved: true, reported: false },
		{ saved: false, reported: true },
		{ saved: true, reported: undefined },
		{ saved: true, reported: 'true' },
	])('rejects a balance from a conflicting or unknown network (%j)', async ({ saved, reported }) => {
		const master = { address: wallet, perp_usd: 10 };
		listWalletsMock.mockResolvedValueOnce({ master, testnet: reported }).mockResolvedValueOnce({ master, testnet: saved });
		mountWizard({ settings: { hyperliquid_has_key: true, hyperliquid_wallet: wallet, hyperliquid_testnet: saved } });
		await step(1);
		button('Test connection').click();
		await flush();
		expect(target.textContent).toContain('Wallet read not verified');
		expect(target.textContent).not.toContain('Connected to Hyperliquid');
		await step(4);
		expect(target.textContent).toContain('Network not confirmed');
		await step(1);
		button('Test connection').click();
		await flush();
		expect(target.textContent).toContain(saved ? 'Connected to Hyperliquid (Testnet)' : 'Connected to Hyperliquid (Mainnet)');
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
	});

	it('keeps a Mainnet warning when exploring Paper on an existing installation', async () => {
		mountWizard({ settings: { hyperliquid_has_key: true, hyperliquid_testnet: false, mainnet_armed: true } });
		await step(1);
		button('Start with Paper').click();
		await flush();
		expect(target.textContent).toContain('Mainnet uses real funds');
		expect(target.textContent).toContain('does not stop existing bots');
		await step(4);
		expect(target.textContent).toContain('Mainnet · real funds');
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
	});

	it('shows the optional Mainnet referral on Hyperliquid selection even when Mainnet is disabled', async () => {
		mountWizard({ settings: { mainnet_armed: false } });
		await step(1);
		button('Connect Hyperliquid').click();
		await flush();
		const link = target.querySelector('a[href="https://app.hyperliquid.xyz/join/FORVEN"]');
		expect(link?.textContent).toContain('Mainnet');
		expect(link?.closest('aside')?.textContent).toContain('You can skip this for Testnet');
		expect(target.querySelector('a[href="https://app.hyperliquid-testnet.xyz/API"]')).toBeTruthy();
		expect(button('Mainnet')).toBeUndefined();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
	});

	it('keeps the referral separate from network selection and authorization', async () => {
		const url = 'https://app.hyperliquid.xyz/join/FORVEN';
		const referral = () => target.querySelector<HTMLAnchorElement>(`a[href="${url}"]`);
		const invoke = vi.fn().mockResolvedValue(undefined);
		vi.stubGlobal('__TAURI__', { core: { invoke } });
		try {
			mountWizard({ settings: { mainnet_armed: true } });
			await step(1);
			expect(referral()).toBeNull();
			button('Connect Hyperliquid').click();
			await flush();
			expect(referral()).toBeTruthy();
			button('Mainnet').click();
			await flush();
			expect(target.textContent).not.toContain('You can skip this for Testnet');
			expect(target.querySelector('a[href="https://app.hyperliquid.xyz/API"]')).toBeTruthy();
			expect(referral()?.relList.contains('sponsored')).toBe(true);
			expect(referral()?.closest('aside')?.textContent).toContain('Forven earns a share');
			expect(invoke).not.toHaveBeenCalled();
			referral()!.click();
			await flush();
			expect(invoke).toHaveBeenCalledExactlyOnceWith('plugin:opener|open_url', { url });
			expect(field('[data-testid="confirm-mainnet"]').checked).toBe(false);
			expect(updateSettingsSectionMock).not.toHaveBeenCalled();
			expect(listWalletsMock).not.toHaveBeenCalled();
			button('Testnet').click();
			await flush();
			expect(referral()?.closest('aside')?.textContent).toContain('You can skip this for Testnet');
			button('Start with Paper').click();
			await flush();
			expect(referral()).toBeNull();
		} finally {
			vi.unstubAllGlobals();
		}
	});

	it('requires explicit Mainnet confirmation even on keyboard submit', async () => {
		listWalletsMock.mockResolvedValueOnce({ master: { address: wallet, perp_usd: 10 }, testnet: false });
		mountWizard({ settings: { mainnet_armed: true } });
		await step(1);
		button('Connect Hyperliquid').click();
		await flush();
		button('Mainnet').click();
		await flush();
		fill('form input[type=text]', wallet);
		fill('#wizard-hl-key', '0x' + 'a'.repeat(64));
		const submit = () => target.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
		await flush();
		submit();
		await flush();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(listWalletsMock).not.toHaveBeenCalled();
		const confirmation = field('[data-testid="confirm-mainnet"]');
		expect(confirmation.checked).toBe(false);
		confirmation.click();
		await flush();
		submit();
		await flush();
		expect(updateSettingsSectionMock).toHaveBeenCalledWith('hyperliquid', expect.objectContaining({ use_testnet: false }));
		expect(target.textContent).toContain('Connected to Hyperliquid (Mainnet)');
		expect(target.textContent).toContain('Order permissions were not tested');
	});

	it('protects an unsaved key and forgets it after an explicit discard', async () => {
		mountWizard();
		await step(1);
		button('Connect Hyperliquid').click();
		await flush();
		fill('#wizard-hl-key', 'temporary-unsaved-value');
		await flush();
		target.querySelector<HTMLElement>('[role=presentation]')!.click();
		await flush();
		expect(target.textContent).toContain('Discard unsaved wallet changes?');
		button('Keep editing').click();
		await flush();
		expect(field('#wizard-hl-key').value).toBe('temporary-unsaved-value');
		field('[data-testid="wizard-next-btn"]').click();
		await flush();
		expect(target.textContent).toContain('Discard unsaved wallet changes?');
		button('Keep editing').click();
		await flush();
		expect(field('#wizard-hl-key').value).toBe('temporary-unsaved-value');
		field('[data-testid="wizard-next-btn"]').click();
		await flush();
		button('Discard changes').click();
		await flush();
		expect(target.querySelector('[data-testid="wizard-step-ai"]')).toBeTruthy();
		await step(1);
		expect(field('#wizard-hl-key').value).toBe('');
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(JSON.stringify(localStorage)).not.toContain('temporary-unsaved-value');
		expect(JSON.stringify(sessionStorage)).not.toContain('temporary-unsaved-value');
	});
});

describe('Wizard data and pace', () => {
	const pace = (label: string) => [...target.querySelectorAll<HTMLButtonElement>('[aria-label="AI usage pace"] button')]
		.find(b => b.textContent?.includes(label))!;
	const bundles = {
		trickle: { strategy_creation_daily_budget: 4 },
		conserve: { strategy_creation_daily_budget: 12 },
		balanced: { strategy_creation_daily_budget: 40 },
		max: { strategy_creation_daily_budget: 120 },
	};
	it('shows the effective preset and commits a full pace in one request', async () => {
		const changed = vi.fn();
		mountWizard({ settings: { throughput_presets: bundles, throughput_preset_effective: 'trickle' }, onSettingsUpdated: changed });
		wizardStep.set(2);
		await flush();
		expect(pace('Trickle').getAttribute('aria-checked')).toBe('true');
		expect(pace('Conserve').getAttribute('aria-checked')).toBe('false');
		pace('Balanced').click();
		await flush();
		expect(updateSettingsSectionMock).toHaveBeenCalledTimes(1);
		expect(updateSettingsSectionMock).toHaveBeenCalledWith('throughput', { preset: 'balanced' });
		expect(changed).toHaveBeenCalledTimes(1);
	});

	it('never calls a custom worker budget Balanced or presents a failed write as saved', async () => {
		mountWizard({ settings: { throughput_presets: bundles, throughput_preset_effective: 'custom',
			research_settings: { strategy_creation_daily_budget: 40 } } });
		wizardStep.set(2);
		await flush();
		expect(target.querySelector('[aria-label="AI usage pace"] [aria-checked=true]')).toBeNull();
		expect(target.textContent).toContain('Custom pace');
		updateSettingsSectionMock.mockRejectedValueOnce(new Error('Save failed'));
		pace('Balanced').click();
		await flush();
		expect(target.textContent).toContain('Save failed');
		expect(target.querySelector('[aria-label="AI usage pace"] [aria-checked=true]')).toBeNull();
	});

	it('retries catalog failures and does not certify an arbitrary local series as ready', async () => {
		mountWizard();
		await flush();
		getCatalogMock.mockRejectedValueOnce(new Error('Catalog busy'));
		wizardStep.set(3);
		await flush();
		expect(target.textContent).toContain('Catalog busy');
		getCatalogMock.mockResolvedValueOnce({ total: 1, rows: [{ symbol: 'BTC-USDT', timeframe: '4h', state: 'breach' }] });
		target.querySelector<HTMLButtonElement>('[data-testid="catalog-retry"]')!.click();
		await flush();
		expect(target.textContent).not.toContain('Catalog busy');
		expect(target.textContent).not.toContain('Ready for backtesting');
		expect(target.textContent).toContain('Check coverage');
	});

	it('offers the full starter pack when existing markets lack the requested timeframes', async () => {
		getCatalogMock.mockResolvedValue({
			total: 3,
			rows: ['BTC-USDT', 'ETH-USDT', 'SOL-USDT'].map((symbol) => ({ symbol, timeframe: '15m', venue: 'canonical', rows: 500 })),
		});
		mountWizard();
		wizardStep.set(3);
		await flush();
		expect(target.textContent).toContain('3 local price series');
		expect(target.querySelector('[data-testid="download-starter-btn"]')).not.toBeNull();
	});

	it('keeps the catalog and starter controls available if recent jobs fail to load', async () => {
		listJobsMock.mockRejectedValueOnce(new Error('Job history busy'));
		mountWizard();
		wizardStep.set(3);
		await flush();
		expect(target.textContent).toContain('Recent download status is unavailable');
		expect(target.querySelector('[data-testid="download-starter-btn"]')).not.toBeNull();
		const retry = [...target.querySelectorAll('button')].find((control) => control.textContent?.includes('Retry job status'))!;
		retry.click();
		await flush();
		expect(target.textContent).not.toContain('Recent download status is unavailable');
	});

	it('does not revive a download poller after the operator leaves the data step', async () => {
		mountWizard();
		await flush();
		let finish!: (value: unknown) => void;
		listJobsMock.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
		wizardStep.set(3);
		await flush();
		wizardStep.set(4);
		await flush();
		const interval = vi.spyOn(globalThis, 'setInterval');
		try {
			finish({ jobs: [{ status: 'running' }] });
			await flush();
			expect(interval).not.toHaveBeenCalled();
		} finally {
			interval.mockRestore();
		}
	});
});

describe('SetupWizardModal (revamped guided onboarding)', () => {
	it('opens the offline editor directly without finishing setup or starting a download', async () => {
		mountWizard();
		await flush();
		const btn = [...target.querySelectorAll('button')].find(b => b.textContent?.includes('Try the offline example'))!;
		btn.click();
		await flush();
		expect(gotoMock).toHaveBeenCalledWith('/backtest/new?example=1');
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();
		expect(startDownloadsMock).not.toHaveBeenCalled();
		expect(reconcileAgentProvidersMock).not.toHaveBeenCalled();
	});

	it('retains the step and destination on a failed completion and retry', async () => {
		mountWizard();
		wizardStep.set(4);
		await flush();
		updateSettingsSectionMock.mockRejectedValueOnce(new Error('503'));
		target.querySelector<HTMLButtonElement>('[data-testid="wizard-launch-lab"]')!.click();
		await flush();
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('Could not save setup progress');
		expect(target.querySelector('[data-testid="wizard-step-ready"]')).toBeTruthy();
		expect(gotoMock).not.toHaveBeenCalled();
		target.querySelector<HTMLButtonElement>('[role="alert"] button')!.click();
		await flush();
		expect(gotoMock).toHaveBeenCalledWith('/lab');
	});

	it('follows only the submitted batch across steps and reports failed jobs', async () => {
		listJobsMock.mockResolvedValue({ jobs: [{ id: 'unrelated', status: 'running', title: 'Other job' }] });
		mountWizard();
		wizardStep.set(3);
		await flush();
		expect(target.querySelector('[aria-label="4. Market Data (upcoming)"]')).toBeTruthy();
		startDownloadsMock.mockResolvedValueOnce({ jobs: [{ id: 'mine', status: 'queued' }] });
		getJobMock.mockRejectedValueOnce(new Error('temporary')).mockResolvedValueOnce({ id: 'mine', status: 'failed' });
		vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
		try {
			target.querySelector<HTMLButtonElement>('[data-testid="download-starter-btn"]')!.click();
			await vi.advanceTimersByTimeAsync(0);
			wizardStep.set(4);
			await vi.advanceTimersByTimeAsync(1);
			expect(target.textContent).toContain('1 queued');
			await vi.advanceTimersByTimeAsync(3000);
			expect(getJobMock).toHaveBeenCalledWith('mine');
			expect(getJobMock).not.toHaveBeenCalledWith('unrelated');
			expect(target.textContent).toContain('Starter download status unavailable');
			await vi.advanceTimersByTimeAsync(3000);
			expect(target.textContent).toContain('1 failed or stopped');
			expect(target.textContent).not.toContain('Starter download status unavailable');
			expect(target.querySelector('[aria-label="4. Market Data (upcoming)"]')).toBeTruthy();
		} finally {
			vi.useRealTimers();
		}
	});

	it('renders the welcoming safety sandbox and 4-stage pipeline on step 1', async () => {
		mountWizard();
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('Welcome to Forven');
		expect(text).toContain('safe sandbox by default');
		expect(text).toContain('Backtest & Gauntlet');
		expect(text).toContain('Paper Trading');
		expect(text).toContain('Exchange (optional)');
	});

	it('defaults to Paper Trading on step 2 with zero warnings and advances without window.confirm', async () => {
		const confirmSpy = vi.spyOn(window, 'confirm');
		mountWizard();
		wizardStep.set(1);
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('Start with Paper Trading');
		expect(text).toContain('Paper Trading is ready — no exchange keys required');
		expect(text).not.toContain('⚠');

		const nextBtn = target.querySelector('[data-testid="wizard-next-btn"]') as HTMLButtonElement;
		expect(nextBtn).toBeTruthy();
		expect(nextBtn.textContent).toContain('Continue with Paper Trading');
		nextBtn.click();
		await flush();

		expect(confirmSpy).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="wizard-step-ai"]')).toBeTruthy();
		confirmSpy.mockRestore();
	});

	it('reveals the guided Hyperliquid API wallet walkthrough when opted in and saves + verifies', async () => {
		const onSettingsUpdated = vi.fn();
		mountWizard({ settings: {}, onSettingsUpdated });
		wizardStep.set(1);
		await flush();

		const hlOption = target.querySelector('[data-testid="trading-mode-hyperliquid"]') as HTMLButtonElement;
		hlOption.click();
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('How to create a safe Hyperliquid API wallet');
		expect(text).toContain('never withdraw funds');

		const inputs = Array.from(target.querySelectorAll('input')) as HTMLInputElement[];
		const walletInput = inputs[0];
		const keyInput = target.querySelector('#wizard-hl-key') as HTMLInputElement;

		walletInput.value = '0x1111111111111111111111111111111111111111';
		walletInput.dispatchEvent(new Event('input', { bubbles: true }));
		keyInput.value = '0x' + 'a'.repeat(64);
		keyInput.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();

		const form = target.querySelector('[data-testid="hyperliquid-guided-form"] form') as HTMLFormElement;
		form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
		await flush();

		expect(updateSettingsSectionMock).toHaveBeenCalledWith('hyperliquid', {
			actual_wallet_address: '0x1111111111111111111111111111111111111111',
			use_testnet: true,
			api_secret_key: '0x' + 'a'.repeat(64),
		});
		expect(onSettingsUpdated).toHaveBeenCalled();
		expect(listWalletsMock).toHaveBeenCalledWith(false);
		expect(target.textContent).toContain('Connected to Hyperliquid (Testnet)');
	});

	it('shows popular AI providers first and folds extra providers behind a toggle', async () => {
		mountWizard();
		wizardStep.set(2);
		await flush();

		expect(target.querySelector('[data-testid="wizard-provider-card-openai"]')).toBeTruthy();
		expect(target.querySelector('[data-testid="wizard-provider-card-anthropic"]')).toBeTruthy();
		expect(target.querySelector('[data-testid="wizard-provider-card-gemini"]')).toBeTruthy();
		expect(target.textContent).toContain('Show 1 more provider');
		expect(target.textContent).not.toContain('Low-cost reasoning');
	});

	it('offers a 1-click starter market data download when catalog is empty', async () => {
		mountWizard();
		wizardStep.set(3);
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('Download a starter market data pack');

		const downloadBtn = target.querySelector('[data-testid="download-starter-btn"]') as HTMLButtonElement;
		expect(downloadBtn).toBeTruthy();
		expect(downloadBtn.textContent).toContain('6 series');

		downloadBtn.click();
		await flush();

		expect(startDownloadsMock).toHaveBeenCalledTimes(1);
		const items = startDownloadsMock.mock.calls[0][0];
		expect(items).toHaveLength(6);
		expect(items[0]).toMatchObject({
			symbol: 'BTC-USDT',
			timeframe: '1h',
			venue: 'canonical',
			history: { mode: 'days', days: 905 },
		});
		expect(target.querySelector('[data-testid="data-jobs-list"]')).toBeTruthy();
		expect(target.textContent).toContain('BTC/USDT 1h (canonical)');
	});

	it('uses a calm inline confirmation strip (not window.confirm) when skipping without AI', async () => {
		const confirmSpy = vi.spyOn(window, 'confirm');
		mountWizard();
		await flush();

		const buttons = Array.from(target.querySelectorAll('button')) as HTMLButtonElement[];
		const skipBtn = buttons.find((b) => (b.textContent || '').includes('Skip setup'));
		expect(skipBtn).toBeTruthy();
		skipBtn!.click();
		await flush();

		expect(confirmSpy).not.toHaveBeenCalled();
		expect(target.querySelector('[data-testid="wizard-skip-confirm"]')).toBeTruthy();
		expect(updateSettingsSectionMock).not.toHaveBeenCalled();

		const confirmYes = target.querySelector('[data-testid="wizard-skip-confirm-yes"]') as HTMLButtonElement;
		confirmYes.click();
		await flush();

		expect(updateSettingsSectionMock).toHaveBeenCalledWith(
			'ui',
			expect.objectContaining({ setup_wizard_completed_at: expect.any(String) }),
		);
		confirmSpy.mockRestore();
	});

	it('reconciles agent providers, saves completion, and launches chosen route from the Ready step', async () => {
		getForvenAuthProvidersMock.mockResolvedValue({
			providers: [
				{ provider: 'openai', status: 'active', configured: true, supports_oauth: true, requires_token: true },
			],
		});
		mountWizard();
		wizardStep.set(4);
		await flush();

		expect(target.textContent).toContain('Your Forven workspace is ready!');
		expect(target.textContent).toContain('Connected: OpenAI');

		const forgeBtn = target.querySelector('[data-testid="wizard-launch-lab"]') as HTMLButtonElement;
		expect(forgeBtn).toBeTruthy();
		forgeBtn.click();
		await flush();

		expect(reconcileAgentProvidersMock).toHaveBeenCalledTimes(1);
		expect(updateSettingsSectionMock).toHaveBeenCalledWith(
			'ui',
			expect.objectContaining({ setup_wizard_completed_at: expect.any(String) }),
		);
		expect(gotoMock).toHaveBeenCalledWith('/lab');
	});
});
