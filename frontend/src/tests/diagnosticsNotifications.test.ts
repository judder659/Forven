import { afterEach, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import NotificationsInbox from '../lib/components/diagnostics/NotificationsInbox.svelte';

const api = vi.hoisted(() => ({
	getNotificationFeed: vi.fn(),
	acknowledgeNotification: vi.fn(),
	acknowledgeNotifications: vi.fn(),
}));

vi.mock('$lib/api', () => api);
vi.mock('$lib/stores/heartbeat', () => ({ triggerHeartbeat: vi.fn() }));
vi.mock('$lib/utils/realtime', () => ({
	createRealtimeRefresh: (refresh: () => void) => ({ start: refresh, stop: vi.fn() }),
}));

afterEach(() => {
	vi.clearAllMocks();
});

it('keeps recovered health alerts in the log with their recovery time', async () => {
	const target = document.createElement('div');
	const recovered = '2026-12-15T09:53:17Z';
	api.getNotificationFeed.mockResolvedValueOnce({ items: [] }).mockResolvedValueOnce({
		items: [{
			id: 15, title: 'Data stream unavailable', severity: 'critical', source: 'health_monitor',
			event_type: 'health_critical', created_at: '2026-12-15T09:21:12Z', recovered_at: recovered,
		}],
	});
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain('No actionable notifications'));
		expect(api.getNotificationFeed).toHaveBeenCalledWith(expect.objectContaining({ actionable: true }));
		Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === 'Log')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Data stream unavailable'));
		expect(target.textContent).toContain('Recovered ' + new Date(recovered).toLocaleString());
		expect(target.textContent).not.toContain('acked');
		expect(api.acknowledgeNotification).not.toHaveBeenCalled();
	} finally {
		await unmount(component);
	}
});
