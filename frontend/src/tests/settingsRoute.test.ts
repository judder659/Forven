import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import SettingsPage from '../routes/settings/+page.svelte';

import { get } from 'svelte/store';
import { clearDirty, dirtyFields, markField, originalValues, pendingValues } from '../lib/settings/dirty';
import { readSettings, refreshSettings } from '../lib/settings/read';

const apiMocks = vi.hoisted(() => ({
	getSettings: vi.fn(),
	getForvenDashboard: vi.fn(),
	getSettingsAuditLog: vi.fn(),
	updateSettingsSection: vi.fn(),
}));

vi.mock('$lib/api', () => apiMocks);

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
});
