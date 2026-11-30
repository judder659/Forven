import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const apiMocks = vi.hoisted(() => ({
	acknowledgeNotification: vi.fn().mockResolvedValue({ ok: true }),
	acknowledgeNotifications: vi.fn().mockResolvedValue({ ok: true, count: 0 }),
	getNotificationFeed: vi.fn().mockResolvedValue({ items: [] }),
}));

const heartbeatMocks = vi.hoisted(() => ({
	triggerHeartbeat: vi.fn(),
}));

vi.mock('$lib/api', () => apiMocks);
vi.mock('$lib/stores/heartbeat', () => heartbeatMocks);

import {
	MAX_NOTIFICATIONS,
	addToast,
	clearSnooze,
	dismissAll,
	dismissToast,
	hydrateBackendNotifications,
	notify,
	snoozeNotifications,
	snoozeUntil,
	toasts,
} from '../lib/stores/toasts';
import { notificationPrefs } from '../lib/stores/notificationPrefs';
import { defaultNotificationPrefs } from '../lib/notifications/catalog';

describe('notification center store', () => {
	beforeEach(() => {
		localStorage.clear();
		toasts.set([]);
		snoozeUntil.set(0);
		notificationPrefs.set(defaultNotificationPrefs());
		apiMocks.acknowledgeNotification.mockReset().mockResolvedValue({ ok: true });
		apiMocks.acknowledgeNotifications.mockReset().mockResolvedValue({ ok: true, count: 0 });
		apiMocks.getNotificationFeed.mockReset().mockResolvedValue({ items: [] });
		heartbeatMocks.triggerHeartbeat.mockReset();
	});

	it('records an event only when its category is enabled', () => {
		expect(notify({ category: 'live_trade_opened', message: 'Live trade opened: LONG BTC' })).not.toBeNull();
		expect(notify({ category: 'paper_trade_opened', message: 'Paper trade opened: LONG BTC' })).toBeNull();
		expect(notify({ category: 'agent_completion', message: 'no in-app notification for this' })).toBeNull();
		expect(notify({ category: 'not_in_the_catalog', message: 'unknown' })).toBeNull();
		expect(get(toasts).map((toast) => toast.category)).toEqual(['live_trade_opened']);
	});

	it('falls back to the catalog default for a switch the backend has not sent', () => {
		notificationPrefs.set({});
		expect(notify({ category: 'approval_required', message: 'Approval needed' })).not.toBeNull();
		expect(notify({ category: 'paper_trade_closed', message: 'quiet by default' })).toBeNull();
	});

	it('snooze clears routine event chatter and drops new routine events, keeping critical alerts and action feedback', () => {
		notify({ category: 'live_trade_opened', message: 'earlier fill' });
		snoozeNotifications(60_000);
		expect(notify({ category: 'live_trade_opened', message: 'routine while snoozed' })).toBeNull();
		expect(notify({ category: 'risk_halt', message: 'Kill switch activated', critical: true })).not.toBeNull();
		expect(addToast('Settings saved', 'success')).not.toBeNull();

		expect(get(toasts).map((toast) => toast.message)).toEqual([
			'Settings saved',
			'Kill switch activated',
		]);
	});

	it('remembers a snooze across reloads', () => {
		const until = Date.now() + 60_000;
		snoozeUntil.set(until);
		expect(localStorage.getItem('forven.notifications.snoozeUntil')).toBe(String(until));
		clearSnooze();
		expect(localStorage.getItem('forven.notifications.snoozeUntil')).toBeNull();
	});

	it('folds a repeat into the existing notification and bubbles it to the top', () => {
		const first = notify({ category: 'live_entry_blocked', message: 'Live open blocked (BTC)', detail: 'S1: cap' });
		addToast('Something in between', 'info');
		const second = notify({ category: 'live_entry_blocked', message: 'Live open blocked (BTC)', detail: 'S1: cap' });

		const list = get(toasts);
		expect(second).toBe(first);
		expect(list).toHaveLength(2);
		expect(list[0].id).toBe(first);
		expect(list[0].repeat).toBe(2);
	});

	it('retains notifications beyond 5 items up to MAX_NOTIFICATIONS, dropping oldest non-critical first', () => {
		notify({ category: 'risk_halt', message: 'critical one', critical: true });
		for (let i = 0; i < MAX_NOTIFICATIONS + 2; i += 1) {
			notify({ category: 'live_trade_opened', message: `fill ${i}` });
		}

		const messages = get(toasts).map((toast) => toast.message);
		expect(messages).toHaveLength(MAX_NOTIFICATIONS);
		// Newest fill is first; oldest critical item is preserved at the tail.
		expect(messages[0]).toBe(`fill ${MAX_NOTIFICATIONS + 1}`);
		expect(messages.at(-1)).toBe('critical one');
	});

	it('persists items to localStorage and clears storage on dismissAll', () => {
		addToast('First', 'info');
		addToast('Second', 'success');
		const stored = JSON.parse(localStorage.getItem('forven.notifications.items_v1') || '[]');
		expect(stored.map((item: { message: string }) => item.message)).toEqual(['Second', 'First']);

		dismissAll();
		expect(get(toasts)).toHaveLength(0);
		expect(localStorage.getItem('forven.notifications.items_v1')).toBeNull();
	});

	it('acknowledges backend-backed notifications on dismiss and dismissAll', async () => {
		const id1 = notify({ category: 'system_critical', message: 'Disk full', critical: true, backendId: 101 });
		notify({ category: 'system_critical', message: 'DB locked', critical: true, backendId: 102 });
		addToast('Local only', 'info');

		dismissToast(id1!);
		expect(apiMocks.acknowledgeNotification).toHaveBeenCalledWith(101);

		dismissAll();
		expect(apiMocks.acknowledgeNotifications).toHaveBeenCalledWith([102]);
	});

	it('hydrates unacknowledged backend notifications without duplicating existing backendIds', async () => {
		notify({ category: 'system_critical', message: 'Already here', critical: true, backendId: 50 });
		apiMocks.getNotificationFeed.mockResolvedValueOnce({
			items: [
				{ id: 50, title: 'Already here', severity: 'critical', created_at: new Date().toISOString(), acknowledged_at: null },
				{ id: 51, title: 'Missed while offline', summary: 'Check health', severity: 'warn', created_at: new Date(Date.now() - 10_000).toISOString(), acknowledged_at: null },
				{ id: 52, title: 'Already acked', severity: 'warn', created_at: new Date(Date.now() - 20_000).toISOString(), acknowledged_at: new Date().toISOString() },
			],
		});

		await hydrateBackendNotifications();

		const list = get(toasts);
		expect(list.map((t) => t.backendId)).toEqual([50, 51]);
		expect(list[1]).toMatchObject({ message: 'Missed while offline', detail: 'Check health', type: 'warning', href: '/diagnostics' });
	});
});
