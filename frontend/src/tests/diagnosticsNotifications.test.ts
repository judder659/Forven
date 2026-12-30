import { afterEach, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import NotificationsInbox from '../lib/components/diagnostics/NotificationsInbox.svelte';
import Diagnostics from '../routes/diagnostics/+page.svelte';

const api = vi.hoisted(() => ({
	getNotificationFeed: vi.fn(),
	getExecutionCheck: vi.fn(),
	getDiagnosticsSnapshot: vi.fn(),
	acknowledgeNotification: vi.fn(),
	acknowledgeNotifications: vi.fn(),
}));

vi.mock('$lib/api', () => api);
vi.mock('$lib/stores/heartbeat', () => ({ triggerHeartbeat: vi.fn() }));
vi.mock('$lib/utils/realtime', () => ({
	createRealtimeRefresh: (refresh: () => void) => ({ start: refresh, stop: vi.fn() }),
}));

vi.mock('$lib/api/executionCheck', () => ({ getExecutionCheck: api.getExecutionCheck }));
vi.mock('$lib/api/diagnostics', () => ({
	getDiagnosticsSnapshot: api.getDiagnosticsSnapshot,
	getResumableTasks: async () => ({ tasks: [] }),
	resumeTask: vi.fn(),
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

const blocked = {
	id: 21, title: 'Live opens suspended', severity: 'warn', source: 'risk',
	event_type: 'trade_blocked', created_at: '2026-12-17T23:53:01Z',
	summary: 'Three failed opens', body: 'Three failed opens', metadata: { strategy_id: 'S1' },
};

it.each(['live_cost_held', 'probation_cost_held'])('links %s to the strategy without running a review', async event_type => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [{ ...blocked, event_type }] });
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain(blocked.title));
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Review netted costs for S1'));
		expect(target.querySelector('a')?.getAttribute('href')).toBe('/lab/strategy/S1#probation');
		expect(api.getExecutionCheck).not.toHaveBeenCalled();
		expect(api.acknowledgeNotification).not.toHaveBeenCalled();
	} finally {
		await unmount(component);
	}
});

it('scopes the green status to runtime checks and shows the entry hold on expansion', async () => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [blocked] });
	api.getDiagnosticsSnapshot.mockResolvedValueOnce({
		overall: 'pass', checks: [{ name: 'database', status: 'pass', detail: {} }],
		summary: { pass: 1, warn: 0, fail: 0 },
	});
	api.getExecutionCheck.mockResolvedValueOnce({
		strategy_id: 'S1', stage: 'live_graduated', executing: true, executable: false,
		kind: 'protective_stop_missing',
	});
	const component = mount(Diagnostics, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain('All checks passed'));
		expect(target.textContent).toContain('Runtime checks');
		expect(target.textContent).not.toContain('All Systems Healthy');
		expect(api.getExecutionCheck).not.toHaveBeenCalled();
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('no protective stop price'));
		expect(target.textContent).toContain('New live entries are blocked');
		expect(target.textContent).toContain('Validate a fixed, trailing or ATR stop');
		expect(target.textContent?.match(/Three failed opens/g)).toHaveLength(1);
		expect(target.querySelector('a')?.getAttribute('href')).toBe('/lab/strategy/S1#probation');
		expect(api.getExecutionCheck).toHaveBeenCalledExactlyOnceWith('S1');
		expect(api.acknowledgeNotification).not.toHaveBeenCalled();
	} finally {
		await unmount(component);
	}
});

it('keeps historical failures readable when checking an older scanner alert fails', async () => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [{
		...blocked, source: 'scanner', event_type: 'trade_failed', metadata: {},
		dedupe_key: 'trade_failed:S2:open:E42', summary: 'Refused E42', body: 'Refused E42',
	}] });
	api.getExecutionCheck.mockRejectedValueOnce(new Error('offline'));
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain('Refused E42'));
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Execution check unavailable'));
		expect(api.getExecutionCheck).toHaveBeenCalledExactlyOnceWith('S2');
		expect(target.textContent).toContain('Refused E42');
		expect(target.textContent).not.toContain('Settings match');
	} finally {
		await unmount(component);
	}
});

it('links newly over-budget strategies without checking live settings for paper alerts', async () => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [{
		...blocked, source: 'watchdog', event_type: 'execution_quality', title: 'Paper fills',
		metadata: { flagged: ['S1', 'S2'], new: ['S2', null, '../settings'] },
		summary: 'One new breach', body: 'Includes historical fills.',
	}] });
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain('Paper fills'));
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Newly over budget'));
		expect(target.textContent).toContain('Includes historical fills.');
		expect([...target.querySelectorAll('a')].map(a => a.getAttribute('href'))).toEqual(['/lab/strategy/S2']);
		expect(api.getExecutionCheck).not.toHaveBeenCalled();
	} finally {
		await unmount(component);
	}
});

it.each(['open', 'close'])('limits the settings check to failed entries for a failed %s', async (action) => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [{
		...blocked, source: 'scanner', event_type: 'trade_failed', title: 'Execution failed',
		metadata: { strategy_id: 'S3', action }, body: 'Failure details',
	}] });
	api.getExecutionCheck.mockResolvedValue({ strategy_id: 'S4', executing: true, executable: true });
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain('Execution failed'));
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Failure details'));
		if (action === 'open') {
			expect(api.getExecutionCheck).toHaveBeenCalledExactlyOnceWith('S3');
			await vi.waitFor(() => expect(target.textContent).toContain('Execution check unavailable'));
		} else {
			expect(api.getExecutionCheck).not.toHaveBeenCalled();
		}
		expect(target.textContent).not.toContain('Settings match');
	} finally {
		await unmount(component);
	}
});

it('opens the group review from a replay notice without running a check', async () => {
	const target = document.createElement('div');
	api.getNotificationFeed.mockResolvedValueOnce({ items: [{ ...blocked, event_type: 'live_engine_review' }] });
	const component = mount(NotificationsInbox, { target });
	try {
		await vi.waitFor(() => expect(target.textContent).toContain(blocked.title));
		target.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click();
		await vi.waitFor(() => expect(target.querySelector('a')?.getAttribute('href')).toBe('/pipeline#live-engine-review'));
		expect(api.getExecutionCheck).not.toHaveBeenCalled();
		expect(api.acknowledgeNotification).not.toHaveBeenCalled();
	} finally {
		await unmount(component);
	}
});
