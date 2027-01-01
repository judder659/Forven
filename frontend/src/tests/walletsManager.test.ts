import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import { ApiError } from '$lib/api/core';
import SettingsAreaView from '../lib/components/settings/SettingsAreaView.svelte';

const api = vi.hoisted(() => ({
	getSettings: vi.fn(),
	listWallets: vi.fn(),
	createSubaccount: vi.fn(),
	registerWallet: vi.fn(),
	removeWallet: vi.fn(),
	transferWallet: vi.fn(),
	classTransfer: vi.fn(),
}));

vi.mock('$lib/api', () => api);
vi.mock('$lib/stores/processTracker', () => ({ addToast: vi.fn() }));

import WalletsManager from '../lib/components/settings/WalletsManager.svelte';
import WalletsBlock from '../lib/components/settings/blocks/WalletsBlock.svelte';

let target: HTMLElement;
let instance: ReturnType<typeof mount> | null = null;

async function flush(): Promise<void> {
	for (let i = 0; i < 4; i += 1) {
		await Promise.resolve();
		await new Promise((resolve) => setTimeout(resolve, 0));
	}
	flushSync();
}

beforeEach(() => {
	api.getSettings.mockResolvedValue({ hyperliquid_testnet: false });
	api.listWallets.mockResolvedValue({
		master: { address: '0x1234567890abcdef1234', perp_usd: 1000, spot_usd: 500 },
		registered: [],
		book_wallets: [],
		discovered: [],
		discovery_error: null,
		books: { enabled: false, long_only: false, long_book_configured: false, short_book_configured: false, named_wallets: [], subaccount_volume_requirement_usd: 0, note: null },
		master_wallet: '0x1234567890abcdef1234',
		wallet_scope: 'mainnet-wallet-scope', testnet: false,
		can_transfer: true,
	});
	api.classTransfer.mockResolvedValue({ status: 'ok' });
	target = document.createElement('div');
	document.body.appendChild(target);
});

function button(text: string): HTMLButtonElement | undefined {
	return [...target.querySelectorAll('button')].find(item => item.textContent?.trim() === text);
}

async function reviewClassTransfer() {
	button('Spot ⇄ Perp')!.click();
	flushSync();
	const amount = target.querySelector('#class-amount-master') as HTMLInputElement;
	amount.value = '250';
	amount.dispatchEvent(new Event('input', { bubbles: true }));
	flushSync();
	button('Send')!.click();
	await flush();
}

afterEach(() => {
	if (instance) unmount(instance);
	instance = null;
	target.remove();
	vi.clearAllMocks();
});

describe('Exchange settings referral', () => {
	it.each([
		{ settings: {}, visible: false },
		{ settings: { hyperliquid_testnet: false, mainnet_armed: false }, visible: false },
		{ settings: { hyperliquid_testnet: true, mainnet_armed: true }, visible: false },
		{ settings: { hyperliquid_testnet: false, mainnet_armed: true, risk_effective: { on_mainnet: false } }, visible: false },
		{ settings: { hyperliquid_testnet: false, mainnet_armed: true }, visible: true },
	])('uses the effective network and mainnet switch for $settings', async ({ settings, visible }) => {
		instance = mount(WalletsBlock, { target, props: { settings } });
		await flush();
		const links = target.querySelectorAll('a[href="https://app.hyperliquid.xyz/join/FORVEN"]');
		expect(links).toHaveLength(visible ? 1 : 0);
	});
});

describe('WalletsManager fund moves', () => {
	it('keeps a draft through unrelated settings changes and discards it when the saved wallet changes', async () => {
		const settings = { hyperliquid_wallet: '0x1234567890abcdef1234', hyperliquid_testnet: false };
		const panel = createClassComponent({
			component: SettingsAreaView, target, props: { area: 'hyperliquid', settings },
		});
		try {
			await flush();
			const draft = () => target.querySelector<HTMLInputElement>('#reg-label')!;
			draft().value = 'First account';
			draft().dispatchEvent(new Event('input', { bubbles: true }));
			panel.$set({ settings: { ...settings, max_concurrent_positions: 4 } });
			await flush();
			expect(draft().value).toBe('First account');
			await reviewClassTransfer();
			expect(target.querySelector('[data-testid="confirm-dialog"]')).not.toBeNull();
			const next = { ...settings, hyperliquid_wallet: '0x567890abcdef12345678' };
			const report = await api.listWallets.mock.results[0].value;
			api.listWallets.mockResolvedValue({
				...report, wallet_scope: 'changed-wallet-scope', master_wallet: next.hyperliquid_wallet, master: { ...report.master, address: next.hyperliquid_wallet },
			});
			api.getSettings.mockResolvedValue(next);
			panel.$set({ settings: next });
			await flush();
			expect(api.listWallets).toHaveBeenCalledTimes(2);
			expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
			expect(target.querySelector(`[title="${next.hyperliquid_wallet}"]`)).not.toBeNull();
			expect(draft().value).toBe('');
			expect(api.classTransfer).not.toHaveBeenCalled();
			expect(api.registerWallet).not.toHaveBeenCalled();
		} finally {
			panel.$destroy();
		}
	});

	it.each(['parent', 'refresh'])('drops a pending move when the %s reports an unconfirmed network', async (source) => {
		const settings = { hyperliquid_testnet: false, mainnet_armed: true };
		const panel = createClassComponent({ component: WalletsBlock, target, props: { settings } });
		try {
			await flush();
			await reviewClassTransfer();
			expect(target.querySelector('[data-testid="confirm-dialog"]')).not.toBeNull();
			const unconfirmed = { ...settings, risk_effective: { on_mainnet: null } };
			if (source === 'parent') panel.$set({ settings: unconfirmed });
			else {
				api.getSettings.mockResolvedValueOnce(unconfirmed);
				button('Refresh')!.click();
			}
			await flush();
			expect(target.querySelector('[data-testid="wallets-network"]')?.textContent).toContain('Network unknown');
			if (source === 'parent') expect(target.querySelector('a[href*="/join/"]')).toBeNull();
			expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
			expect(button('Spot ⇄ Perp')).toBeUndefined();
			expect(api.classTransfer).not.toHaveBeenCalled();
		} finally {
			panel.$destroy();
		}
	});

	it('confirms a spot to perp move on mainnet before sending it', async () => {
		instance = mount(WalletsManager, { target, props: { onMainnet: true } });
		await flush();
		expect(target.querySelector('[data-testid="wallets-network"]')?.textContent).toContain('Mainnet');

		await reviewClassTransfer();

		expect(api.classTransfer).not.toHaveBeenCalled();
		const dialog = target.querySelector('[data-testid="confirm-dialog"]');
		expect(dialog?.textContent).toContain('Mainnet (real money)');
		(target.querySelector('[data-testid="confirm-dialog-go"]') as HTMLButtonElement).click();
		await flush();

		expect(api.classTransfer).toHaveBeenCalledWith(null, 250, true, 'mainnet-wallet-scope');
	});

	it('drops private balances on access loss and ignores an older refresh that finishes afterwards', async () => {
		instance = mount(WalletsManager, { target, props: { onMainnet: true } });
		await flush();
		const original = await api.listWallets.mock.results[0].value;
		const address = `[title="${original.master.address}"]`;
		expect(target.querySelector(address)).not.toBeNull();

		let finishOld!: (value: unknown) => void;
		api.listWallets.mockReturnValueOnce(new Promise(resolve => { finishOld = resolve; }));
		button('Refresh')!.click();
		await flush();
		expect(target.querySelector(address)).toBeNull();
		api.listWallets.mockRejectedValueOnce(new ApiError(403, 'Operator access withdrawn'));
		window.dispatchEvent(new Event('forven:reconnected'));
		await flush();
		finishOld(original);
		await flush();

		expect(target.querySelector('[role="alert"]')?.textContent).toContain('Operator access withdrawn');
		expect(target.querySelector(address)).toBeNull();
		expect(button('Spot ⇄ Perp')).toBeUndefined();
		button('Refresh')!.click();
		await flush();
		expect(target.querySelector(address)).not.toBeNull();
		expect(button('Spot ⇄ Perp')).toBeDefined();
	});

	it('discards a pending fund move after refresh fails and requires a new review after reconnect', async () => {
		instance = mount(WalletsManager, { target, props: { onMainnet: true } });
		await flush();
		await reviewClassTransfer();
		expect(target.querySelector('[data-testid="confirm-dialog"]')).not.toBeNull();
		api.listWallets.mockRejectedValueOnce(new Error('Forven is reconnecting'));
		button('Refresh')!.click();
		await flush();
		expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
		expect(button('Spot ⇄ Perp')).toBeUndefined();
		expect(api.classTransfer).not.toHaveBeenCalled();

		const previous = await api.listWallets.mock.results[0].value;
		api.listWallets.mockResolvedValue({ ...previous, wallet_scope: 'testnet-wallet-scope', testnet: true });
		api.getSettings.mockResolvedValueOnce({ hyperliquid_testnet: true });
		window.dispatchEvent(new Event('forven:reconnected'));
		await flush();
		expect(target.querySelector('[data-testid="wallets-network"]')?.textContent).toContain('Testnet');
		expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
		expect(api.classTransfer).not.toHaveBeenCalled();
	});
});

it('preserves the reconnected wallet and its new draft when an earlier-network transfer finishes', async () => {
	const panel = createClassComponent({
		component: WalletsManager, target, props: { onMainnet: true },
	});
	try {
		await flush();
		const firstReport = await api.listWallets.mock.results[0].value;
		let finishOld!: (value: unknown) => void;
		api.classTransfer.mockReturnValueOnce(new Promise(resolve => { finishOld = resolve; }));
		await reviewClassTransfer();
		target.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-go"]')!.click();
		await flush();
		expect(api.classTransfer).toHaveBeenCalledTimes(1);

		window.dispatchEvent(new Event('forven:disconnected'));
		api.getSettings.mockResolvedValue({ hyperliquid_testnet: true });
		api.listWallets.mockResolvedValue({ ...firstReport, wallet_scope: 'testnet-wallet-scope', testnet: true });
		panel.$set({ onMainnet: false });
		window.dispatchEvent(new Event('forven:reconnected'));
		await flush();
		expect(target.querySelector('[data-testid="wallets-network"]')?.textContent).toContain('Testnet');
		const draft = target.querySelector<HTMLInputElement>('#reg-label')!;
		draft.value = 'New testnet wallet';
		draft.dispatchEvent(new Event('input', { bubbles: true }));
		await flush();

		finishOld({ status: 'ok' });
		await flush();

		expect(target.querySelector<HTMLInputElement>('#reg-label')?.value).toBe('New testnet wallet');
		expect(api.classTransfer).toHaveBeenCalledTimes(1);
		expect(api.registerWallet).not.toHaveBeenCalled();
	} finally {
		panel.$destroy();
	}
});

it('rechecks the reviewed wallet scope before submitting a fund move', async () => {
	instance = mount(WalletsManager, { target, props: { onMainnet: true } });
	await flush();
	await reviewClassTransfer();
	const original = await api.listWallets.mock.results[0].value;
	api.listWallets.mockResolvedValueOnce({ ...original, wallet_scope: 'changed-book-wallet-scope' });

	target.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-go"]')!.click();
	await flush();

	expect(api.listWallets).toHaveBeenLastCalledWith(true);
	expect(api.classTransfer).not.toHaveBeenCalled();
	expect(target.querySelector('[role="alert"]')?.textContent).toContain('wallet or network changed');
});

it('never submits a pending wallet preflight after a disconnect', async () => {
	instance = mount(WalletsManager, { target, props: { onMainnet: true } });
	await flush();
	await reviewClassTransfer();
	const original = await api.listWallets.mock.results[0].value;
	let finishOld!: (value: unknown) => void;
	api.listWallets.mockReturnValueOnce(new Promise(resolve => { finishOld = resolve; }));

	target.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-go"]')!.click();
	await flush();
	window.dispatchEvent(new Event('forven:disconnected'));
	window.dispatchEvent(new Event('forven:reconnected'));
	await flush();
	finishOld(original);
	await flush();

	expect(api.classTransfer).not.toHaveBeenCalled();
	expect(button('Spot ⇄ Perp')).toBeDefined();
	expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
});

it.each([
	{ scope: undefined, testnet: false, error: 'Wallet actions require a verified account and network' },
	{ scope: 'wrong-network-scope', testnet: true, error: 'disagree about the network' },
])('withholds wallet writes without a verified scope and matching network', async ({ scope, testnet, error }) => {
	const original = await api.listWallets();
	api.listWallets.mockResolvedValue({ ...original, wallet_scope: scope, testnet });
	instance = mount(WalletsManager, { target, props: { onMainnet: true } });
	await flush();

	expect(target.querySelector('[role="alert"]')?.textContent).toContain(error);
	expect(button('Spot ⇄ Perp')).toBeUndefined();
	expect(target.querySelector('[data-testid="confirm-dialog"]')).toBeNull();
});

it('shows only direct named-wallet perp and spot balances, including a verified zero', async () => {
	const original = await api.listWallets();
	api.listWallets.mockResolvedValue({
		...original,
		registered: [
			{ label: 'research', address: '0x34567890abcdef123456', perp_usd: null, spot_usd: 40, equity_usd: 2500, open_trades: 0, bots: [] },
			{ label: 'flat', address: '0x4567890abcdef1234567', perp_usd: 0, spot_usd: null, equity_usd: 900, open_trades: 0, bots: [] },
			{ label: 'active', address: '0x567890abcdef12345678', perp_usd: 75, spot_usd: null, equity_usd: 1200, open_trades: 0, bots: [] },
		],
	});
	instance = mount(WalletsManager, { target, props: { onMainnet: true } });
	await flush();
	const balance = (label: string, column: number) => [...target.querySelectorAll('tbody tr')]
		.find((row) => row.querySelector('td')?.textContent?.trim() === label)?.querySelectorAll('td')[column]?.textContent;

	expect(balance('research', 2)).toBe('—');
	expect(balance('research', 3)).toBe('$40');
	expect(balance('flat', 2)).toBe('$0');
	expect(balance('active', 2)).toBe('$75');
});
