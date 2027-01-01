import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount } from 'svelte';

const { getSettingsAuditLogMock, getForvenDashboardMock } = vi.hoisted(() => ({
	getSettingsAuditLogMock: vi.fn(),
	getForvenDashboardMock: vi.fn(),
}));

vi.mock('$lib/api', () => ({
	getSettingsAuditLog: getSettingsAuditLogMock,
	getForvenDashboard: getForvenDashboardMock,
}));

import SettingsHome from '../lib/components/settings/sections/SettingsHome.svelte';

let target: HTMLElement;
let instance: any;

afterEach(() => {
	if (instance) unmount(instance);
	target?.remove();
	if (typeof window !== 'undefined') {
		window.location.hash = '';
	}
});

beforeEach(() => {
	getSettingsAuditLogMock.mockReset();
	getForvenDashboardMock.mockReset();
	getSettingsAuditLogMock.mockResolvedValue([]);
	getForvenDashboardMock.mockResolvedValue({ execution_mode: 'paper' });
});

async function flush(): Promise<void> {
	await Promise.resolve();
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

describe('SettingsHome', () => {
	it('loads runtime state without waiting for the audit log and keeps paper wallets optional', async () => {
		getSettingsAuditLogMock.mockReturnValue(new Promise(() => {}));
		getForvenDashboardMock.mockResolvedValue({ daemon_running: false, paused: false });
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target, props: { settings: { exchange: 'hyperliquid', trading_mode: 'paper', hyperliquid_testnet: true } },
		});
		await flush();
		expect(target.textContent).toContain('Daemon off');
		expect(target.textContent).toContain('Paper');
		expect(target.textContent).toContain('Hyperliquid');
		expect(target.textContent).toContain('0 issues');
		expect(target.textContent).not.toContain('Orders go to');
	});

	it('distinguishes missing status and audit data from an empty audit and permits a retry', async () => {
		getForvenDashboardMock.mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ paused: true });
		getSettingsAuditLogMock.mockRejectedValueOnce(new Error('offline'));
		const event = { id: 'pipeline.drawdown', from: 12, to: 10, at: '2026-04-17T10:00:00Z', actor: 'ui' };
		getSettingsAuditLogMock.mockResolvedValue([event, { ...event, from: 10, to: 8 }]);
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, { target, props: {
			settings: { hyperliquid_testnet: false, mainnet_armed: 'false' }
		} });
		await flush();
		expect(target.textContent).not.toContain('No recent setting changes');
		expect(target.textContent).not.toContain('are armed');
		const retries = [...target.querySelectorAll('button')].filter((btn) => btn.textContent?.includes('Retry'));
		expect(retries).toHaveLength(2);
		for (const button of retries) button.click();
		await flush();
		expect(target.textContent).toContain('Paused');
		expect(target.textContent?.match(/pipeline\.drawdown/g)).toHaveLength(2);
		expect(target.textContent).not.toContain('Retry');
	});

	it('renders the four daily-control tiles', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: { trading_mode: 'paper', self_healing_enabled: true },
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();

		const text = target.textContent || '';
		expect(text).toContain('System');
		expect(text).toContain('Real money');
		expect(target.querySelector('[data-testid="home-network"]')?.textContent).toContain('Unknown');
		expect(text).toContain('Kill Switch');
		expect(text).toContain('Automation');
	});

	it.each([
		{ savedTestnet: true, mainnet: true, armed: true, status: 'Mainnet · armed', note: 'Mainnet can use real funds.' },
		{ savedTestnet: true, mainnet: true, armed: false, status: 'Mainnet', note: 'New Mainnet entries are blocked until armed' },
		{ savedTestnet: true, mainnet: true, armed: 'false', status: 'Mainnet', note: 'Arming status unknown' },
		{ savedTestnet: false, mainnet: false, armed: true, status: 'Testnet · simulated', note: 'simulated funds' },
		{ savedTestnet: true, mainnet: 'false', armed: true, status: 'Unknown', note: 'Check the network' },
		{ savedTestnet: true, mainnet: undefined, armed: false, status: 'Unknown', note: 'Check the network' },
	])('shows $status for effective mainnet=$mainnet and arming=$armed', async ({ savedTestnet, mainnet, armed, status, note }) => {
		target = document.createElement('div');
		document.body.appendChild(target);
		const settings = {
			exchange: 'hyperliquid', trading_mode: 'paper', hyperliquid_testnet: savedTestnet, mainnet_armed: armed,
			risk_effective: mainnet === undefined ? undefined : { on_mainnet: mainnet },
		};
		instance = mount(SettingsHome, { target, props: { settings } });
		await flush();
		const tile = target.querySelector('[data-testid="home-network"]');
		expect(tile?.textContent?.trim()).toBe(status);
		expect(tile?.closest('button')?.textContent).toContain(note);
		expect(settings.hyperliquid_testnet).toBe(savedTestnet);
		if (savedTestnet) expect(target.textContent).toContain('0 issues');
	});

	it.each([
		[undefined, 'Unknown'],
		[false, 'Not tripped'],
		[true, 'TRIPPED'],
	] as const)('reports a halt flag of %s without inferring auto-trigger enablement', async (flag, expected) => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: { dashboard: {risk: {kill_switch_active: flag}} },
		});
		await flush();
		expect(target.querySelector('a[href="/risk"]')?.textContent).toContain(expected);
	});

	it('renders a recently-changed entry after getSettingsAuditLog resolves', async () => {
		getSettingsAuditLogMock.mockResolvedValue([
			{ id: 'risk.max_daily_loss', from: 200, to: 150, at: '2026-04-17T10:00:00Z', actor: 'ui' },
		]);

		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: { trading_mode: 'paper' },
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();
		await flush();

		expect(getSettingsAuditLogMock).toHaveBeenCalled();
		const text = target.textContent || '';
		expect(text).toContain('risk.max_daily_loss');
	});

	it('formats object and null audit values via the str() helper', async () => {
		getSettingsAuditLogMock.mockResolvedValue([
			{
				id: 'system.some_object',
				from: null,
				to: { mode: 'live', verbose: true },
				at: '2026-04-17T11:00:00Z',
				actor: 'ui',
			},
			{
				id: 'system.cleared',
				from: 'old',
				to: null,
				at: '2026-04-17T12:00:00Z',
				actor: 'ui',
			},
		]);

		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: { trading_mode: 'paper' },
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();
		await flush();

		const text = target.textContent || '';
		// Object `to` should be serialized to JSON-ish output — exercises the
		// `typeof v === 'object' && v !== null` → JSON.stringify branch.
		expect(text).toContain('"mode":"live"');
		// Null `to` should produce the em-dash fallback — exercises the
		// `v == null` branch.
		expect(text).toContain('—');
	});

	it('renders a needs-config callout when hyperliquid has no credentials', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: {
					exchange: 'hyperliquid',
					hyperliquid_wallet: '',
					hyperliquid_has_key: false,
					trading_mode: 'paper',
				},
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();

		const text = target.textContent || '';
		expect(text.toLowerCase()).toContain('hyperliquid');
	});

	it('does not flag an unconnected Discord as a setup gap — notifications still reach the app', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: {
					notification_level: 'all',
					discord_bot_token_configured: false,
					discord_webhook_configured: false,
				},
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();

		const text = (target.textContent || '').toLowerCase();
		expect(text).not.toContain('no discord transport');
	});

	it('exposes a working settings search input', async () => {
		target = document.createElement('div');
		document.body.appendChild(target);
		instance = mount(SettingsHome, {
			target,
			props: {
				settings: {},
				dashboard: { execution_mode: 'paper' },
			},
		});
		await flush();

		const input = target.querySelector('input[type="search"]') as HTMLInputElement;
		expect(input).toBeTruthy();
		expect(input.getAttribute('role')).toBe('combobox');
	});
});
