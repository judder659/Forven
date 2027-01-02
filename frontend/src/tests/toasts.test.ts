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
	invalidateNotificationConnection,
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
		invalidateNotificationConnection();
		toasts.set([]);
		snoozeUntil.set(0);
		notificationPrefs.set(defaultNotificationPrefs());
		apiMocks.acknowledgeNotification.mockReset().mockImplementation(async id => ({
			ok: true, item: { id, status: 'acknowledged' },
		}));
		apiMocks.acknowledgeNotifications.mockReset().mockImplementation(async ids => ({
			ok: true, count: ids.length, items: ids.map((id: number) => ({ id, status: 'acknowledged' })),
		}));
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
		const stored = JSON.parse(localStorage.getItem('forven.notifications.items_v1') || '{}').items;
		expect(stored.map((item: { message: string }) => item.message)).toEqual(['Second', 'First']);

		dismissAll();
		expect(get(toasts)).toHaveLength(0);
		expect(localStorage.getItem('forven.notifications.items_v1')).toBeNull();
	});

	it('acknowledges backend-backed notifications on dismiss and dismissAll', async () => {
		const id1 = notify({ category: 'system_critical', message: 'Disk full', critical: true, backendId: 101, ackToken: 'token-101' });
		notify({ category: 'system_critical', message: 'DB locked', critical: true, backendId: 102, ackToken: 'token-102' });
		addToast('Local only', 'info');

		await dismissToast(id1!);
		expect(apiMocks.acknowledgeNotification).toHaveBeenCalledWith(101, 'token-101');

		await dismissAll();
		expect(apiMocks.acknowledgeNotifications).toHaveBeenCalledWith([102], { 102: 'token-102' });
	});

	it('keeps a backend alert when its acknowledgement fails and permits retry', async () => {
		const id = notify({ category: 'system_critical', message: 'Disk full', backendId: 101, ackToken: 'token-101' })!;
		apiMocks.acknowledgeNotification.mockRejectedValueOnce(new Error('Offline'));
		await expect(dismissToast(id)).rejects.toThrow('Offline');
		expect(get(toasts).map(item => item.backendId)).toEqual([101]);
		expect(heartbeatMocks.triggerHeartbeat).not.toHaveBeenCalled();

		apiMocks.acknowledgeNotification.mockResolvedValueOnce({
			ok: true, item: { id: 101, status: 'acknowledged' },
		});
		await dismissToast(id);
		expect(get(toasts)).toEqual([]);
		expect(heartbeatMocks.triggerHeartbeat).toHaveBeenCalledOnce();
	});

	it('keeps distinct backend alerts and leaves an unverified bulk acknowledgement visible', async () => {
		const input = { category: 'system_critical', message: 'Disk full' };
		notify({ ...input, backendId: 101, ackToken: 'token-101' });
		notify({ ...input, backendId: 102, ackToken: 'token-102' });
		apiMocks.acknowledgeNotifications.mockResolvedValueOnce({
			ok: true, count: 1, items: [{ id: 101, status: 'acknowledged' }],
		});
		await expect(dismissAll()).rejects.toThrow(/some acknowledgements/i);
		expect(apiMocks.acknowledgeNotifications).toHaveBeenCalledWith([102, 101], { 102: 'token-102', 101: 'token-101' });
		expect(get(toasts).map(item => item.backendId)).toEqual([102]);
	});

	it('does not resurrect an acknowledged alert from a feed already in flight', async () => {
		const id = notify({ category: 'system_critical', message: 'Disk full', backendId: 101, ackToken: 'token-101' })!;
		let finish!: () => void;
		apiMocks.getNotificationFeed.mockReturnValueOnce(new Promise(resolve => {
			finish = () => resolve({ items: [{ id: 101, title: 'Disk full', severity: 'critical', ack_token: 'token-101' }] });
		}));
		const read = hydrateBackendNotifications();
		apiMocks.acknowledgeNotification.mockResolvedValueOnce({ ok: true, item: { id: 101, status: 'acknowledged' } });
		await dismissToast(id);
		finish();
		await read;
		expect(get(toasts)).toEqual([]);
	});

	it('hydrates unacknowledged backend notifications without duplicating existing backendIds', async () => {
		notify({ category: 'system_critical', message: 'Already here', critical: true, backendId: 50, ackToken: 'token-50' });
		apiMocks.getNotificationFeed.mockResolvedValueOnce({
			items: [
				{ id: 50, title: 'Already here', severity: 'critical', ack_token: 'token-50', created_at: new Date().toISOString(), acknowledged_at: null },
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
it('uses the new profile’s critical alert when an older stored row shares its numeric ID', async () => {
	apiMocks.acknowledgeNotification.mockClear();
	localStorage.setItem('forven.notifications.items_v1', JSON.stringify([{
		id: 'cached-profile-a', backendId: 1, message: 'Previous profile is healthy',
		type: 'info', repeat: 1, duration: 5000, createdAt: Date.now() - 60_000,
	}]));
	vi.resetModules();
	const current = await import('../lib/stores/toasts');
	apiMocks.getNotificationFeed.mockResolvedValueOnce({ items: [{
		id: 1, title: 'Risk halt: current profile requires reconciliation', severity: 'critical',
		created_at: new Date().toISOString(), acknowledged_at: null, status: 'open', ack_token: 'current-alert-token',
	}] });

	await current.hydrateBackendNotifications();

	const alert = get(current.toasts).find(item => item.backendId === 1);
	expect.soft(alert?.message).toBe('Risk halt: current profile requires reconciliation');
	expect.soft(alert?.critical).toBe(true);
	await current.dismissToast('cached-profile-a');
	expect(apiMocks.acknowledgeNotification).not.toHaveBeenCalled();
});

it.each(['same-profile', 'new-profile'])('restores cached event history only for a verified %s', async (scope) => {
	localStorage.setItem('forven.notifications.items_v1', JSON.stringify({
		scope: 'same-profile',
		items: [{ id: 'history', category: 'live_trade_closed', message: 'A prior fill', type: 'info',
			repeat: 1, duration: 5000, createdAt: Date.now() - 10_000 }],
	}));
	vi.resetModules();
	const current = await import('../lib/stores/toasts');
	expect(get(current.toasts)).toEqual([]);
	apiMocks.getNotificationFeed.mockResolvedValueOnce({ notification_scope: scope, items: [] });

	await current.hydrateBackendNotifications();

	expect(get(current.toasts).map(item => item.message)).toEqual(scope === 'same-profile' ? ['A prior fill'] : []);
});

it('drops an earlier feed and acknowledgement after a notification profile changes', async () => {
	vi.resetModules();
	const current = await import('../lib/stores/toasts');
	current.invalidateNotificationConnection();
	apiMocks.acknowledgeNotification.mockClear();
	const earlier = { id: 1, title: 'Prior profile', severity: 'warn', ack_token: 'prior-token' };
	apiMocks.getNotificationFeed.mockResolvedValueOnce({ notification_scope: 'prior', items: [earlier] });
	await current.hydrateBackendNotifications();
	const oldId = get(current.toasts).find(item => item.backendId === 1)!.id;
	let finishAck!: (value: unknown) => void;
	apiMocks.acknowledgeNotification.mockReturnValueOnce(new Promise(resolve => { finishAck = resolve; }));
	const ack = current.dismissToast(oldId);
	await Promise.resolve();
	expect(apiMocks.acknowledgeNotification).toHaveBeenCalledExactlyOnceWith(1, 'prior-token');

	let finishRead!: (value: unknown) => void;
	apiMocks.getNotificationFeed.mockReturnValueOnce(new Promise(resolve => { finishRead = resolve; }));
	const read = current.hydrateBackendNotifications();
	current.invalidateNotificationConnection();
	apiMocks.getNotificationFeed.mockResolvedValueOnce({
		notification_scope: 'next',
		items: [{ id: 1, title: 'Current critical alert', severity: 'critical', ack_token: 'next-token' }],
	});
	await current.hydrateBackendNotifications();
	finishRead({ notification_scope: 'prior', items: [earlier] });
	finishAck({ ok: true, item: { id: 1, status: 'acknowledged' } });
	await Promise.all([read, ack]);

	expect(get(current.toasts).map(item => item.message)).toEqual(['Current critical alert']);
});

it('keeps the confirmed alert over a late realtime payload with a different receipt', async () => {
	vi.resetModules();
	const current = await import('../lib/stores/toasts');
	current.invalidateNotificationConnection();
	const verified = { id: 1, title: 'Current alert', severity: 'critical', ack_token: 'current-token' };
	apiMocks.getNotificationFeed.mockResolvedValue({ notification_scope: 'current-profile', items: [verified] });
	await current.hydrateBackendNotifications();
	current.notify({
		category: 'system_critical', message: 'Earlier status', type: 'error', backendId: 1,
		backendScope: 'current-profile', ackToken: 'earlier-token',
	});
	await current.hydrateBackendNotifications();

	expect(get(current.toasts).map(item => item.message)).toEqual(['Current alert']);
});

it.each([
	{ title: 'Current alert', token: 'reviewed-token', acknowledged: true },
	{ title: 'Another row with the same ID', token: 'reviewed-token', acknowledged: false },
	{ title: 'Current alert', token: undefined, acknowledged: false },
])('verifies active data before acknowledging a legacy realtime notice (%j)', async ({ title, token, acknowledged }) => {
	vi.resetModules();
	const current = await import('../lib/stores/toasts');
	current.invalidateNotificationConnection();
	apiMocks.acknowledgeNotification.mockClear().mockResolvedValueOnce({ ok: true, item: { id: 101, status: 'acknowledged' } });
	const id = current.notify({ category: 'system_critical', message: 'Current alert', type: 'error', backendId: 101 })!;
	apiMocks.getNotificationFeed.mockResolvedValueOnce({
		items: [{ id: 101, title, severity: 'critical', ack_token: token }],
	});

	if (acknowledged) {
		await current.dismissToast(id);
		expect(apiMocks.acknowledgeNotification).toHaveBeenCalledExactlyOnceWith(101, 'reviewed-token');
	} else {
		await expect(current.dismissToast(id)).rejects.toThrow('could not be verified');
		expect(apiMocks.acknowledgeNotification).not.toHaveBeenCalled();
	}
	expect(apiMocks.getNotificationFeed).toHaveBeenLastCalledWith({ limit: 1, before_id: 102 });
});
