import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import LaunchBanner from '../lib/components/LaunchBanner.svelte';
import Inbox from '../lib/components/diagnostics/NotificationsInbox.svelte';
import Diagnostics from '../routes/diagnostics/+page.svelte';

const api = vi.hoisted(() => ({
	getDiagnosticsSnapshot: vi.fn(),
	getResumableTasks: vi.fn(),
	resumeTask: vi.fn(),
	getNotificationFeed: vi.fn(),
	acknowledgeNotification: vi.fn(),
	acknowledgeNotifications: vi.fn(),
	refresh: () => Promise.resolve(),
}));

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/api', () => api);
vi.mock('$lib/api/diagnostics', () => api);
vi.mock('$lib/stores/heartbeat', () => ({ triggerHeartbeat: vi.fn() }));
vi.mock('$lib/utils/realtime', () => ({
	createRealtimeRefresh: (refresh: () => Promise<void>) => {
		api.refresh = refresh;
		return { start: refresh, stop: vi.fn() };
	},
}));

const task = { id: 5, display_id: 'T00005', title: 'Continue the report', type: 'research', checkpoint_count: 2 };
const first = { id: 8, ack_token: 'first-token', title: 'First notification', severity: 'warn', source: 'scheduler', event_type: 'job_error' };
const second = { ...first, id: 7, ack_token: 'second-token', title: 'Second notification' };
const incoming = { ...first, id: 9, ack_token: 'incoming-token', title: 'Incoming notification' };
let target: HTMLDivElement;
let view: ReturnType<typeof mount>;

function deferred<T>() {
	let resolve!: (value: T) => void;
	let reject!: (err: Error) => void;
	const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
	return { promise, resolve, reject };
}

function button(text: string) {
	const result = [...target.querySelectorAll('button')].find(b => b.textContent?.trim() === text);
	if (!result) throw new Error(`Button missing: ${text}`);
	return result;
}

beforeEach(() => {
	target = document.createElement('div');
	sessionStorage.clear();
	api.getResumableTasks.mockResolvedValue({ tasks: [task] });
	api.getDiagnosticsSnapshot.mockResolvedValue({
		overall: 'pass', checks: [{ name: 'database', status: 'pass', detail: {} }],
		summary: { pass: 1, warn: 0, fail: 0 },
	});
	api.getNotificationFeed.mockResolvedValue({ items: [] });
});

afterEach(async () => {
	await unmount(view);
	vi.resetAllMocks();
	vi.restoreAllMocks();
});

it('keeps health results when operator access to interrupted runs fails', async () => {
	api.getResumableTasks.mockRejectedValue(new Error('Operator access required'));
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('Operator access required'));
	expect(target.textContent).toContain('All checks passed');
	expect(target.textContent).not.toContain('No interrupted runs');
});

it('shows an available task before health checks finish, even if they subsequently fail', async () => {
	const checks = deferred<never>();
	api.getDiagnosticsSnapshot.mockReturnValueOnce(checks.promise);
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain(task.title));
	checks.reject(new Error('Health offline'));
	await vi.waitFor(() => expect(target.textContent).toContain('Health offline'));
	expect(button('Resume').disabled).toBe(false);
});

it('removes previously available runs when a refresh loses operator access', async () => {
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain(task.title));
	api.getResumableTasks.mockRejectedValueOnce(new Error('Access changed'));
	button('Run checks now').click();
	await vi.waitFor(() => expect(target.textContent).toContain('Access changed'));
	expect(target.textContent).not.toContain(task.title);
});

it('rechecks runtime and interrupted runs promptly after the backend reconnects', async () => {
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('All checks passed'));
	expect(button('Resume').disabled).toBe(false);
	api.getDiagnosticsSnapshot.mockResolvedValueOnce({
		overall: 'fail', checks: [{ name: 'protection', status: 'fail', detail: {} }],
		summary: { pass: 0, warn: 0, fail: 1 },
	});
	api.getResumableTasks.mockRejectedValueOnce(new Error('Operator access was refused'));
	window.dispatchEvent(new Event('forven:reconnected'));
	await tick();
	expect(api.getDiagnosticsSnapshot).toHaveBeenCalledTimes(2);
	await vi.waitFor(() => expect(target.textContent).toContain('Failures Detected'));
	expect(target.textContent).toContain('Operator access was refused');
	expect(target.textContent).not.toContain(task.title);
});

it.each([
	{ type: ' Trade_Execution ' }, { type: 'phantom_repair' }, { review_receipt: true }, { checkpoint_count: 0 },
	{ provider_receipt_hold: true },
])(
	'prevents bulk replay of runs needing individual review %j', async warning => {
		api.getResumableTasks.mockResolvedValue({ tasks: [task, { ...task, id: 6, ...warning }] });
		view = mount(LaunchBanner, { target });
		await vi.waitFor(() => expect(target.textContent).toContain('Review individually'));
		expect(button('Resume all').disabled).toBe(true);
		button('Resume all').click();
		expect(api.resumeTask).not.toHaveBeenCalled();
	},
);

it('requires confirmation before resuming a run with unverified charges', async () => {
	api.getResumableTasks.mockResolvedValue({ tasks: [{ ...task, review_receipt: true }] });
	const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('provider receipt'));
	button('Resume (caution)').click();
	expect(confirm).toHaveBeenCalledWith(expect.stringContaining('charge'));
	expect(api.resumeTask).not.toHaveBeenCalled();
});

it('does not offer Resume for a provider receipt hold', async () => {
	api.getResumableTasks.mockResolvedValue({ tasks: [{ ...task, provider_receipt_hold: true }] });
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('Reconcile the outstanding provider receipt'));
	expect([...target.querySelectorAll('button')].some(item => item.textContent?.trim().startsWith('Resume'))).toBe(false);
	expect(api.resumeTask).not.toHaveBeenCalled();
});

it('allows an explicitly reviewed restart with no checkpoint and an unverified receipt', async () => {
	api.getResumableTasks
		.mockResolvedValueOnce({ tasks: [{ ...task, checkpoint_count: 0, review_receipt: true }] })
		.mockResolvedValue({ tasks: [] });
	api.resumeTask.mockResolvedValue({ ok: true, task_id: task.id });
	const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
	view = mount(Diagnostics, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('No checkpoint saved'));
	button('Resume (caution)').click();
	await vi.waitFor(() => expect(target.textContent).toContain('re-queued'));
	expect(confirm).toHaveBeenCalledWith(expect.stringContaining('repeat work'));
	expect(confirm).toHaveBeenCalledWith(expect.stringContaining('provider receipt'));
	expect(api.resumeTask).toHaveBeenCalledExactlyOnceWith(task.id);
});

it('keeps the server refusal visible after refreshing the banner', async () => {
	api.resumeTask.mockRejectedValueOnce(new Error('Review the task approval'));
	view = mount(LaunchBanner, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('Resume all'));
	button('Resume all').click();
	await vi.waitFor(() => expect(target.textContent).toContain('Review the task approval'));
	expect(api.getResumableTasks).toHaveBeenCalledTimes(2);
	expect(api.resumeTask).toHaveBeenCalledExactlyOnceWith(5);
});

it('preserves a new notification and a successful acknowledgement when an earlier one fails', async () => {
	api.getNotificationFeed.mockResolvedValueOnce({ items: [first, second] });
	const request = deferred<never>();
	api.acknowledgeNotification.mockReturnValueOnce(request.promise).mockResolvedValueOnce({ ok: true, item: { ...second, status: 'acknowledged' } });
	view = mount(Inbox, { target });
	await vi.waitFor(() => expect(target.textContent).toContain(first.title));
	const actions = target.querySelectorAll<HTMLButtonElement>('[title="Mark as acknowledged"]');
	actions[0].click();
	actions[1].click();
	await vi.waitFor(() => expect(target.textContent).not.toContain(second.title));
	api.getNotificationFeed.mockResolvedValueOnce({ items: [incoming, first] });
	await api.refresh();
	request.reject(new Error('Retry later'));
	await vi.waitFor(() => expect(target.textContent).toContain('Retry later'));
	expect(target.textContent).toContain(incoming.title);
	expect(target.textContent).toContain(first.title);
	expect(target.textContent).not.toContain(second.title);
});

it('does not let a stale poll restore acknowledged items or hide incoming alerts', async () => {
	api.getNotificationFeed.mockResolvedValueOnce({ items: [first, second] });
	api.acknowledgeNotifications.mockResolvedValueOnce({ ok: true, items: [first, second].map(item => ({ ...item, status: 'acknowledged' })) });
	view = mount(Inbox, { target });
	await vi.waitFor(() => expect(target.textContent).toContain(first.title));
	const poll = deferred<unknown>();
	api.getNotificationFeed.mockReturnValueOnce(poll.promise);
	const refresh = api.refresh();
	button('Acknowledge all').click();
	await vi.waitFor(() => expect(target.textContent).not.toContain(first.title));
	expect(api.acknowledgeNotifications).toHaveBeenCalledExactlyOnceWith(
		[8, 7], { 8: 'first-token', 7: 'second-token' },
	);
	poll.resolve({ items: [incoming, first, second] });
	await refresh;
	await tick();
	expect(target.textContent).toContain(incoming.title);
	expect(target.textContent).not.toContain(second.title);
	expect(target.textContent).not.toContain(first.title);
});

it('keeps the active alert when a previous profile acknowledges the same numeric ID', async () => {
	api.getNotificationFeed.mockResolvedValueOnce({ notification_scope: 'earlier', items: [first] });
	const request = deferred<unknown>();
	api.acknowledgeNotification.mockReturnValueOnce(request.promise);
	view = mount(Inbox, { target });
	await vi.waitFor(() => expect(target.textContent).toContain(first.title));
	button('Ack').click();
	expect(api.acknowledgeNotification).toHaveBeenCalledExactlyOnceWith(8, 'first-token');
	const current = { ...first, title: 'Current critical alert', severity: 'critical', ack_token: 'replacement-token' };
	api.getNotificationFeed.mockResolvedValueOnce({ notification_scope: 'replacement', items: [current] });
	await api.refresh();
	request.resolve({ ok: true, item: { ...first, status: 'acknowledged' } });
	await tick();
	expect(target.textContent).toContain(current.title);
	expect(target.textContent).not.toContain(first.title);
	expect(button('Ack').disabled).toBe(false);
});

it('keeps the latest log after switching tabs twice while a request is pending', async () => {
	const previous = deferred<unknown>();
	api.getNotificationFeed.mockResolvedValueOnce({ items: [] })
		.mockReturnValueOnce(previous.promise).mockResolvedValueOnce({ items: [incoming] });
	view = mount(Inbox, { target });
	await vi.waitFor(() => expect(target.textContent).toContain('No actionable notifications'));
	button('Log').click();
	await tick();
	button('Inbox').click();
	await tick();
	button('Log').click();
	await vi.waitFor(() => expect(target.textContent).toContain(incoming.title));
	previous.resolve({ items: [first] });
	await previous.promise;
	await tick();
	expect(target.textContent).toContain(incoming.title);
	expect(target.textContent).not.toContain(first.title);
});
