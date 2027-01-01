import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import SettingsPage from '../routes/settings/+page.svelte';
import SettingsSaveBar from '../lib/components/settings/shell/SettingsSaveBar.svelte';

import { get } from 'svelte/store';
import { clearDirty, dirtyFields, markField, originalValues, pendingValues } from '../lib/settings/dirty';
import { readSettings, refreshSettings } from '../lib/settings/read';

const apiMocks = vi.hoisted(() => ({
	getSettings: vi.fn(),
	getForvenDashboard: vi.fn(),
	getSettingsAuditLog: vi.fn(),
	updateSettingsSection: vi.fn(),
	getProfile: vi.fn(),
	listWallets: vi.fn(),
	classTransfer: vi.fn(),
	createSubaccount: vi.fn(),
	registerWallet: vi.fn(),
	removeWallet: vi.fn(),
	transferWallet: vi.fn(),
}));

vi.mock('$lib/api', () => apiMocks);
vi.mock('$lib/api/profile', () => ({ getProfile: apiMocks.getProfile, putProfile: vi.fn() }));

const nav = vi.hoisted(() => ({
	guard: null as null | ((navigation: { cancel: () => void; to: { url: URL } | null }) => void),
}));

vi.mock('$app/navigation', () => ({
	beforeNavigate: vi.fn((callback) => {
		nav.guard = callback;
	}),
	goto: vi.fn(),
}));

let target: HTMLElement;
let instance: any;

async function flush(): Promise<void> {
	await Promise.resolve();
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

beforeEach(() => {
	clearDirty();
	originalValues.set({});
	pendingValues.set({});
	apiMocks.getSettings.mockResolvedValue({
		exchange: 'hyperliquid',
		trading_mode: 'paper',
		max_daily_loss_pct: 1.5,
		risk: {},
		pipeline: {},
	});
	apiMocks.getForvenDashboard.mockResolvedValue({});
	apiMocks.getSettingsAuditLog.mockResolvedValue([]);
	apiMocks.updateSettingsSection.mockResolvedValue({ status: 'ok' });
	apiMocks.getProfile.mockResolvedValue({ exists: true, structured: { name: 'Test user', preferences: {} }, body: '' });
	if (typeof window !== 'undefined') {
		window.location.hash = '';
	}
});

afterEach(() => {
	if (instance) unmount(instance);
	instance = null;
	target?.remove();
	vi.clearAllMocks();
});

describe('Settings page shell', () => {
	it('coalesces reads and ignores late pre-save responses without wiping newer drafts', async () => {
		let resolveOld!: (value: unknown) => void;
		apiMocks.getSettings.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve; }));
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target });
		await flush();
		const old = readSettings();
		expect(apiMocks.getSettings).toHaveBeenCalledTimes(1);
		markField('risk.max_daily_loss_pct', 0.85);
		refreshSettings();
		await flush();
		expect(apiMocks.getSettings).toHaveBeenCalledTimes(2);
		resolveOld({ max_daily_loss_pct: 5 });
		await old;
		await flush();
		expect(get(originalValues)['risk.max_daily_loss_pct']).toBe(1.5);
		expect(get(pendingValues)['risk.max_daily_loss_pct']).toBe(0.85);
		expect(get(dirtyFields).has('risk.max_daily_loss_pct')).toBe(true);
	});

	it('opens field areas without fetching the overview and retries a failed settings read', async () => {
		window.location.hash = '#trading';
		apiMocks.getSettings.mockRejectedValueOnce(new Error('temporary failure'));
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target });
		await flush();
		expect(target.textContent).toContain('temporary failure');
		const retry = [...target.querySelectorAll('button')].find((button) => button.textContent?.includes('Retry'));
		expect(retry).toBeTruthy();
		retry!.click();
		await flush();
		expect(target.textContent).toContain('Real money');
		expect(apiMocks.getForvenDashboard).not.toHaveBeenCalled();
		expect(apiMocks.getSettingsAuditLog).not.toHaveBeenCalled();
	});

	it('refreshes clean Research settings and preserves newer edits', async () => {
		window.location.hash = '#backtesting';
		const settings = { setup_wizard_completed_at: '2026-12-01T00:00:00Z' };
		apiMocks.getSettings.mockResolvedValueOnce({ ...settings, research_settings: { candidate_min_feed_coverage_pct: 40 } });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target });
		await flush();
		const field = target.querySelector<HTMLInputElement>('[data-testid="research-min-feed-coverage-pct"]')!;
		expect(field.valueAsNumber).toBe(40);

		apiMocks.getSettings.mockResolvedValue({ ...settings, research_settings: { candidate_min_feed_coverage_pct: 80 } });
		refreshSettings();
		await flush();
		expect(field.valueAsNumber).toBe(80);

		field.value = '60';
		field.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();
		apiMocks.getSettings.mockResolvedValue({ ...settings, research_settings: { candidate_min_feed_coverage_pct: 70 } });
		refreshSettings();
		await flush();
		expect(field.valueAsNumber).toBe(60);
		expect(target.textContent).toContain('Unsaved research changes');
	});

	it('renders the sidebar with area labels', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target, props: {} });
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('Overview');
		expect(text).toContain('Strategy pipeline');
		expect(text).toContain('Live trading & risk');
		expect(text).toContain('Data');
		expect(text).toContain('Notifications');
		expect(text).toContain('System');
		expect(text).toContain('Danger zone');
	});

	it('defaults to the Home section when no hash is set', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target, props: {} });
		await flush();

		// Home section renders the Daily Controls label or one of the tile labels.
		const text = target.textContent || '';
		expect(text).toMatch(/Daily Controls|Kill switch|Trading mode/i);
	});

	it('switches to the Trading section when hash is #trading', async () => {
		window.location.hash = '#trading';
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target, props: {} });
		await flush();

		const text = target.textContent || '';
		// Trading section renders manifest-driven subsection headings.
		expect(text).toContain('Real money');
	});

	it('calls getSettings on mount', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target, props: {} });
		await flush();

		expect(apiMocks.getSettings).toHaveBeenCalled();
	});

	it('"Discard & leave" really discards the pending edits', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target, props: {} });
		await flush();

		markField('risk.max_daily_loss', 999);
		expect(get(dirtyFields).size).toBe(1);
		const cancel = vi.fn();
		nav.guard!({ cancel, to: { url: new URL('http://localhost/approval') } });
		await flush();
		expect(cancel).toHaveBeenCalled();

		const discard = [...target.querySelectorAll('button')].find((b) => b.textContent?.includes('Discard'));
		discard!.click();
		await flush();

		expect(get(dirtyFields).size).toBe(0);
		expect(get(pendingValues)).toEqual({});
	});

	it('keeps an unsaved assistant profile under hash navigation until explicitly discarded', async () => {
		window.location.hash = '#ai';
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target });
		await flush();
		const name = target.querySelector<HTMLInputElement>('input[placeholder="Your name"]')!;
		expect(name.value).toBe('Test user');
		name.value = 'Unsaved name';
		name.dispatchEvent(new Event('input'));
		markField('risk.max_daily_loss_pct', 0.85);
		await flush();
		window.location.hash = '#data';
		await flush();
		expect(window.location.hash).toBe('#ai');
		const dialog = target.querySelector('[role="dialog"][aria-labelledby="settings-leave-title"]')!;
		expect(dialog.textContent).toContain('assistant profile');
		expect(name.value).toBe('Unsaved name');
		[...dialog.querySelectorAll('button')].find((button) => button.textContent?.includes('Discard'))!.click();
		await flush();
		expect(window.location.hash).toBe('#data');
		expect(target.querySelector('[data-testid="assistant-profile"]')).toBeNull();
		expect(get(pendingValues)['risk.max_daily_loss_pct']).toBe(0.85);
	});
});

it('rejects a wallet action on the previous account after a credential save commits and settings refresh fails', async () => {
	window.location.hash = '#hyperliquid';
	const originalAccount = '0x1234567890abcdef1234';
	const nextAccount = '0x567890abcdef12345678';
	let serverAccount = originalAccount;
	let finishSave!: () => void;
	apiMocks.getSettings.mockResolvedValue({ hyperliquid_wallet: originalAccount, hyperliquid_testnet: true });
	apiMocks.listWallets.mockResolvedValue({
		master: { address: originalAccount, perp_usd: 1000, spot_usd: 500 },
		master_wallet: originalAccount, registered: [], book_wallets: [], discovered: [],
		discovery_error: null, can_transfer: true, wallet_scope: 'original-scope', testnet: true,
		books: { subaccount_volume_requirement_usd: 100000 },
	});
	apiMocks.updateSettingsSection.mockImplementation((_section, payload) => new Promise((resolve) => {
		finishSave = () => {
			serverAccount = payload.hyperliquid_wallet;
			apiMocks.getSettings.mockRejectedValue(new Error('Could not reload settings'));
			resolve({ updated_at: '2026-12-30T12:00:00Z' });
		};
	}));
	apiMocks.classTransfer.mockImplementation(async () => ({ status: 'ok', submittedFrom: serverAccount }));
	target = document.createElement('div');
	document.body.appendChild(target);
	instance = mount(SettingsPage, { target });
	const saveBar = mount(SettingsSaveBar, { target, props: { currentValues: {} } });
	const button = (label: string) => [...target.querySelectorAll('button')].find((item) => item.textContent?.trim() === label);
	try {
		await flush();
		expect(target.querySelector(`[title="${originalAccount}"]`)).not.toBeNull();
		markField('hyperliquid.actual_wallet_address', nextAccount);
		await flush();
		button('Save all')!.click();
		await flush();
		expect(apiMocks.updateSettingsSection).toHaveBeenCalledWith('hyperliquid', { hyperliquid_wallet: nextAccount });
		expect(button('Spot ⇄ Perp')).toBeUndefined();
		finishSave();
		await flush();
		expect(serverAccount).toBe(nextAccount);
		expect(target.textContent).toContain('Saved values may be out of date');
		expect(button('Spot ⇄ Perp')).toBeUndefined();
		expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
		expect(apiMocks.classTransfer).not.toHaveBeenCalled();

		const previous = await apiMocks.listWallets.mock.results[0].value;
		apiMocks.getSettings.mockResolvedValue({ hyperliquid_wallet: nextAccount, hyperliquid_testnet: true });
		apiMocks.listWallets.mockResolvedValue({
			...previous, master_wallet: nextAccount, master: { ...previous.master, address: nextAccount }, wallet_scope: 'next-scope',
		});
		button('Retry settings')!.click();
		await flush();
		expect(target.querySelector(`[title="${nextAccount}"]`)).not.toBeNull();
		expect(button('Spot ⇄ Perp')).toBeDefined();
	} finally {
		unmount(saveBar);
	}
});

describe('Settings network choice on upgrade', () => {
	const id = 'hyperliquid.use_testnet';
	const control = () => document.getElementById(id);
	const button = (label: string) => [...target.querySelectorAll('button')].find((item) => item.textContent?.trim() === label);

	async function openExchange(network: boolean | null | undefined, overrides: Record<string, unknown> = {}): Promise<void> {
		window.location.hash = '#hyperliquid';
		apiMocks.getSettings.mockResolvedValue({
			exchange: 'hyperliquid',
			trading_mode: network === undefined ? 'paper' : 'live',
			hyperliquid_wallet: network === undefined ? '' : '0x1234567890abcdef1234',
			hyperliquid_testnet: network,
			...overrides,
		});
		apiMocks.listWallets.mockRejectedValue(new Error('No synthetic wallet connection'));
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsPage, { target });
		await flush();
	}

	const emptyCredentials = { hyperliquid_wallet: '', hyperliquid_api_address: '', hyperliquid_has_key: false };

	it('shows external recovery instructions without offering a Settings network choice', async () => {
		await openExchange(null, { ...emptyCredentials, risk_effective: { on_mainnet: null } });
		expect(control()).toBeInstanceOf(HTMLOutputElement);
		expect(control()).toHaveTextContent('Network not confirmed');
		expect(target.textContent).toContain('FORVEN_HL_USE_TESTNET');
		expect(get(dirtyFields).has(id)).toBe(false);
		expect(apiMocks.updateSettingsSection).not.toHaveBeenCalled();
	});

	it.each([
		{ hyperliquid_has_key: true },
		{ hyperliquid_api_address: '0x1234567890abcdef1234' },
	])('allows explicit Settings confirmation when there is a saved credential without a wallet address %j', async (credential) => {
		await openExchange(null, { ...emptyCredentials, ...credential, risk_effective: { on_mainnet: null } });
		expect(control()).toBeInstanceOf(HTMLSelectElement);
		expect((control() as HTMLSelectElement).value).toBe('');
	});

	it.each([true, false])('saves an explicit network-only choice (%s) from unconfirmed settings', async (testnet) => {
		await openExchange(null);
		const saveBar = mount(SettingsSaveBar, { target, props: { currentValues: {} } });
		try {
			const select = control() as HTMLSelectElement;
			expect(select).toBeInstanceOf(HTMLSelectElement);
			expect(select.selectedOptions[0].textContent).toBe('Network not confirmed');
			expect(select.querySelector<HTMLOptionElement>('option[value="testnet"]')?.selected).toBe(false);
			expect(select.querySelector<HTMLOptionElement>('option[value="mainnet"]')?.selected).toBe(false);
			expect(get(originalValues)[id]).toBeNull();
			expect(button('Save all')).toBeUndefined();

			select.value = testnet ? 'testnet' : 'mainnet';
			select.dispatchEvent(new Event('change', { bubbles: true }));
			await flush();
			expect(get(pendingValues)[id]).toBe(testnet);
			apiMocks.updateSettingsSection.mockImplementationOnce(async () => {
				const settings = await apiMocks.getSettings();
				apiMocks.getSettings.mockResolvedValue({ ...settings, hyperliquid_testnet: testnet });
				return { status: 'ok' };
			});
			button('Save all')!.click();
			await flush();

			const dialog = target.querySelector('[data-testid="confirm-dialog"]');
			if (testnet) {
				expect(dialog).toBeNull();
			} else {
				expect(dialog?.textContent).toContain('live orders can use real funds');
				expect(apiMocks.updateSettingsSection).not.toHaveBeenCalled();
				const confirm = dialog?.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-go"]')!;
				expect(confirm.disabled).toBe(true);
				const phrase = dialog?.querySelector<HTMLInputElement>('[data-testid="confirm-dialog-phrase"]')!;
				phrase.value = 'LIVE';
				phrase.dispatchEvent(new Event('input', { bubbles: true }));
				await flush();
				confirm.click();
				await flush();
			}
			expect(apiMocks.updateSettingsSection).toHaveBeenCalledExactlyOnceWith('hyperliquid', { hyperliquid_testnet: testnet });
			expect(get(originalValues)[id]).toBe(testnet);
			expect(get(dirtyFields).has(id)).toBe(false);
			expect(control()).toBeInstanceOf(HTMLInputElement);
			expect((control() as HTMLInputElement).checked).toBe(testnet);
		} finally {
			unmount(saveBar);
		}
	});

	it('leaves the network unconfirmed when resetting the exchange group to defaults', async () => {
		await openExchange(null);
		const group = target.querySelector('#group-hl-credentials')!;
		const reset = [...group.querySelectorAll('button')].find((item) => item.textContent?.trim() === 'Reset group to defaults')!;
		reset.click();
		await flush();
		expect(reset.textContent).toContain('Click again to reset');
		reset.click();
		await flush();

		expect(get(pendingValues)['trading-mode.trading_mode']).toBe('paper');
		expect(get(dirtyFields).has(id)).toBe(false);
		expect((control() as HTMLSelectElement).value).toBe('');
		expect(apiMocks.updateSettingsSection).not.toHaveBeenCalled();
	});

	it.each([undefined, true, false])('keeps the existing toggle for default or confirmed settings (%s)', async (testnet) => {
		await openExchange(testnet);
		const checkbox = control() as HTMLInputElement;
		expect(checkbox).toBeInstanceOf(HTMLInputElement);
		expect(checkbox.type).toBe('checkbox');
		expect(checkbox.checked).toBe(testnet ?? true);

		checkbox.click();
		await flush();
		checkbox.click();
		await flush();
		expect(get(dirtyFields).has(id)).toBe(false);
		expect(apiMocks.updateSettingsSection).not.toHaveBeenCalled();
	});
});
