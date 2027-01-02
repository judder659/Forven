import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import { get } from 'svelte/store';

const navMocks = vi.hoisted(() => ({
	goto: vi.fn(),
}));

const apiMocks = vi.hoisted(() => ({
	acknowledgeNotification: vi.fn().mockResolvedValue({ ok: true }),
	acknowledgeNotifications: vi.fn().mockResolvedValue({ ok: true, count: 0 }),
	getNotificationFeed: vi.fn().mockResolvedValue({ items: [] }),
	getNotificationPreferences: vi.fn().mockResolvedValue({}),
	updateNotificationPreferences: vi.fn().mockResolvedValue({}),
}));

vi.mock('$app/navigation', () => navMocks);
vi.mock('$lib/api', () => apiMocks);

import NotificationCenter from '../lib/components/NotificationCenter.svelte';
import { addToast, notify, snoozeUntil, toasts } from '../lib/stores/toasts';
import { notificationPrefs } from '../lib/stores/notificationPrefs';
import { defaultNotificationPrefs } from '../lib/notifications/catalog';

let target: HTMLElement;
let instance: any;

async function flush(): Promise<void> {
	await Promise.resolve();
	await new Promise((r) => setTimeout(r, 0));
	await Promise.resolve();
}

function render() {
	target = document.createElement('div');
	document.body.appendChild(target);
	instance = mount(NotificationCenter, { target });
}

beforeEach(() => {
	localStorage.clear();
	toasts.set([]);
	snoozeUntil.set(0);
	notificationPrefs.set(defaultNotificationPrefs());
	navMocks.goto.mockReset();
	apiMocks.acknowledgeNotification.mockReset().mockResolvedValue({ ok: true });
	apiMocks.acknowledgeNotifications.mockReset().mockResolvedValue({ ok: true, count: 0 });
	apiMocks.updateNotificationPreferences.mockReset().mockImplementation(async updates => updates);
});

afterEach(() => {
	if (instance) unmount(instance);
	target?.remove();
});

describe('NotificationCenter component', () => {
	it('shows the bell icon without a badge when empty, and shows a count badge when notifications arrive', async () => {
		render();
		await flush();

		const trigger = target.querySelector('[data-testid="notification-center-trigger"]') as HTMLButtonElement;
		expect(trigger).not.toBeNull();
		expect(target.querySelector('[data-testid="notification-badge"]')).toBeNull();

		addToast('First alert', 'info');
		addToast('Second alert', 'error');
		await flush();

		const badge = target.querySelector('[data-testid="notification-badge"]');
		expect(badge?.textContent?.trim()).toBe('2');
	});

	it('opens a scrollable panel showing all notifications and allows dismissing individual items and all items', async () => {
		addToast('Older info', 'info');
		notify({ category: 'live_trade_opened', message: 'Live trade opened: LONG BTC', href: '/live-trades' });
		notify({ category: 'approval_required', message: 'Approval needed', type: 'warning', href: '/agents#decisions' });

		render();
		await flush();

		const trigger = target.querySelector('[data-testid="notification-center-trigger"]') as HTMLButtonElement;
		trigger.click();
		await flush();

		const panel = target.querySelector('[data-testid="notification-center-panel"]');
		expect(panel).not.toBeNull();

		const items = Array.from(target.querySelectorAll('[data-testid="notification-item"]'));
		expect(items).toHaveLength(3);
		expect(items[0].textContent).toContain('Approval needed');
		expect(items[1].textContent).toContain('Live trade opened: LONG BTC');
		expect(items[2].textContent).toContain('Older info');

		// Dismiss the first item individually
		const dismissBtn = items[0].querySelector('button[aria-label="Dismiss notification"]') as HTMLButtonElement;
		dismissBtn.click();
		await flush();

		expect(target.querySelectorAll('[data-testid="notification-item"]')).toHaveLength(2);
		expect(target.querySelector('[data-testid="notification-badge"]')?.textContent?.trim()).toBe('2');

		// Dismiss all remaining items
		const dismissAllBtn = target.querySelector('[data-testid="dismiss-all-notifications"]') as HTMLButtonElement;
		dismissAllBtn.click();
		await flush();

		expect(target.querySelectorAll('[data-testid="notification-item"]')).toHaveLength(0);
		expect(target.querySelector('[data-testid="notification-badge"]')).toBeNull();
		expect(panel?.textContent).toContain('No notifications.');
	});

	it('navigates and closes the panel when clicking a notification with an href', async () => {
		notify({ category: 'live_trade_opened', message: 'Live trade opened: LONG ETH', href: '/live-trades' });
		render();
		await flush();

		(target.querySelector('[data-testid="notification-center-trigger"]') as HTMLButtonElement).click();
		await flush();

		const openBtn = target.querySelector('[data-testid="notification-item"] button[title="Open"]') as HTMLButtonElement;
		openBtn.click();
		await flush();

		expect(navMocks.goto).toHaveBeenCalledWith('/live-trades');
		expect(target.querySelector('[data-testid="notification-center-panel"]')).toBeNull();
	});

	it('reports an offline acknowledgement without hiding the backend notification', async () => {
		notify({ category: 'system_critical', message: 'Important issue', backendId: 101, ackToken: 'token-101' });
		apiMocks.acknowledgeNotification.mockRejectedValueOnce(new Error('Offline'));
		render();
		target.querySelector<HTMLButtonElement>('[data-testid="notification-center-trigger"]')!.click();
		await flush();
		target.querySelector<HTMLButtonElement>('[aria-label="Dismiss notification"]')!.click();
		await flush();
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('Offline');
		expect(target.querySelector('[data-testid="notification-item"]')?.textContent).toContain('Important issue');
	});

	it('reviews a named mute before writing, and supports undo', async () => {
		notify({ category: 'approval_required', message: 'Approval needed', type: 'warning' });
		render();
		target.querySelector<HTMLButtonElement>('[data-testid="notification-center-trigger"]')!.click();
		await flush();
		const click = async (name: string) => {
			Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === name)!.click();
			await flush();
		};
		await click('Mute');
		expect(target.textContent).toContain('Mute “Approval needed”');
		expect(apiMocks.updateNotificationPreferences).not.toHaveBeenCalled();
		await click('Mute category');
		expect(apiMocks.updateNotificationPreferences).toHaveBeenCalledWith({ popup_approval_required: false });
		await click('Undo');
		expect(apiMocks.updateNotificationPreferences).toHaveBeenLastCalledWith({ popup_approval_required: true });
	});

	it('closes on Escape key and supports pausing/resuming notifications', async () => {
		render();
		await flush();

		(target.querySelector('[data-testid="notification-center-trigger"]') as HTMLButtonElement).click();
		await flush();

		// Open Pause menu and select 15 min
		const pauseBtn = Array.from(target.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Pause');
		pauseBtn?.click();
		await flush();

		const option15m = Array.from(target.querySelectorAll('button')).find((b) => b.textContent?.includes('15 min'));
		option15m?.click();
		await flush();

		expect(get(snoozeUntil)).toBeGreaterThan(Date.now());
		expect(target.querySelector('[data-testid="snooze-strip"]')).not.toBeNull();

		// Resume
		const resumeBtn = Array.from(target.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Resume');
		resumeBtn?.click();
		await flush();
		expect(get(snoozeUntil)).toBe(0);

		// Press Escape to close
		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
		await flush();
		expect(target.querySelector('[data-testid="notification-center-panel"]')).toBeNull();
	});
});
