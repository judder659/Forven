import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { get } from 'svelte/store';
import { ApiError } from '../lib/api/core';

const { getUpdateStatusMock, applyUpdateMock, setUpdateChannelMock, checkHealthMock, getUpdateRuntimeMock } = vi.hoisted(() => ({
	getUpdateStatusMock: vi.fn(),
	applyUpdateMock: vi.fn(),
	setUpdateChannelMock: vi.fn(),
	checkHealthMock: vi.fn(),
	getUpdateRuntimeMock: vi.fn(),
}));

vi.mock('$lib/api/updates', () => ({
	getUpdateStatus: getUpdateStatusMock,
	getUpdateRuntime: getUpdateRuntimeMock,
	applyUpdate: applyUpdateMock,
	setUpdateChannel: setUpdateChannelMock,
}));

vi.mock('$lib/api', () => ({
	checkHealth: checkHealthMock,
}));

vi.mock('svelte/transition', () => ({
	fade: () => ({ duration: 0 }),
	fly: () => ({ duration: 0 }),
}));

import {
	updateStatus,
	refreshUpdateStatus,
	updateChecking,
	updateError,
	updateProgress,
	updatePanelOpen,
	runUpdate,
	runScheduledUpdateCheck,
	dismissUpdateProgress,
	snoozeUpdate,
	readJustUpdated,
	clearJustUpdated,
} from '../lib/stores/updateStatus';
import type { UpdateStatus } from '../lib/api/updates';
import UpdatePanel from '../lib/components/settings/UpdatePanel.svelte';
import UpdatePill from '../lib/components/updates/UpdatePill.svelte';
import WhatsNewPanel from '../lib/components/updates/WhatsNewPanel.svelte';
import AfterUpdateCard from '../lib/components/updates/AfterUpdateCard.svelte';

const RELEASE = {
	version: '0.2.0',
	tag: 'v0.2.0',
	sha: 'abc123def456'.padEnd(40, 'a'),
	sha_short: 'abc123def',
	date: '2026-11-02T07:00:00+00:00',
	title: 'Forven 0.2.0',
	urgent: false,
	sections: [
		{ title: 'New', items: ['Weekly releases with notes'] },
		{ title: 'Fixes', items: ['The update banner no longer appears for every change'] },
	],
};

const OLD = { boot_id: 'original', install_id: 'local', boot_sha: 'f'.repeat(40), version: '0.1.34' };
const NEW = { ...OLD, boot_id: 'replacement', boot_sha: RELEASE.sha, version: RELEASE.version };
const APPLIED = {
	status: 'updated', restart_pending: true, from_version: OLD.version, to_version: NEW.version,
	from_sha: OLD.boot_sha, to_sha: NEW.boot_sha,
};
const RESTART_DEADLINE_MS = 36 * 60_000;

function stableStatus(overrides: Partial<UpdateStatus> = {}): UpdateStatus {
	return {
		supported: true,
		channel: 'stable',
		channel_locked: false,
		current_version: '0.1.34',
		current_sha: OLD.boot_sha,
		install_id: OLD.install_id,
		target_remote: 'origin',
		target_branch: 'main',
		update_available: true,
		can_apply: true,
		urgent: false,
		behind: 12,
		target_sha: RELEASE.sha,
		target_version: '0.2.0',
		pending_releases: [RELEASE],
		latest_release: RELEASE,
		releases: [RELEASE],
		...overrides,
	};
}

let target: HTMLElement;
let instances: any[] = [];

function render(component: any) {
	const instance = mount(component, { target });
	instances.push(instance);
	flushSync();
	return instance;
}

async function flush(): Promise<void> {
	for (let i = 0; i < 4; i += 1) await Promise.resolve();
	flushSync();
}

beforeEach(() => {
	target = document.createElement('div');
	document.body.appendChild(target);
	dismissUpdateProgress();
	localStorage.clear();
	sessionStorage.clear();
	getUpdateRuntimeMock.mockReset().mockResolvedValue(OLD);
	getUpdateStatusMock.mockReset();
	applyUpdateMock.mockReset();
	checkHealthMock.mockReset().mockResolvedValue({ status: 'ok' });
	updateStatus.set(null);
	updateError.set(null);
	updateProgress.set(null);
	updatePanelOpen.set(false);
});

afterEach(() => {
	for (const instance of instances) unmount(instance);
	instances = [];
	target.remove();
	vi.useRealTimers();
});

describe('Update checks', () => {
	it('keeps failed remote checks eligible for retry and never claims to be current', async () => {
		const failed = stableStatus({
			update_available: false, can_apply: false, cached: true, fetch_failed: true,
			reason: 'Check your Git remote and retry.', checked_at: '2026-12-02T03:04:05Z'
		});
		getUpdateStatusMock.mockResolvedValue(failed);
		await runScheduledUpdateCheck();
		await runScheduledUpdateCheck();
		expect(getUpdateStatusMock.mock.calls).toEqual([[true], [true]]);
		updatePanelOpen.set(true);
		render(UpdatePanel);
		render(WhatsNewPanel);
		expect(target.textContent).toContain(failed.reason);
		expect(target.textContent?.toLowerCase()).not.toContain('up to date');
		expect(target.textContent).not.toContain('Last checked');
	});

	it('reports cached details and shows the package build separately from the last release', async () => {
		updateStatus.set(stableStatus({
			current_version: '0.7.0', commits_past_release: 15, package_version: '1.0.0',
			update_available: false, can_apply: false, cached: true
		}));
		render(UpdatePanel);
		expect(target.textContent).toContain('1.0.0');
		expect(target.textContent).toContain('0.7.0');
		expect(target.textContent?.toLowerCase()).toContain('cached');
		expect(target.textContent?.toLowerCase()).not.toContain('up to date');
	});

	it('ignores an older response after a newer check has completed', async () => {
		let resolve!: (status: UpdateStatus) => void;
		getUpdateStatusMock.mockReturnValueOnce(new Promise<UpdateStatus>((ok) => { resolve = ok; }));
		const older = refreshUpdateStatus(false, true);
		const fresh = stableStatus();
		getUpdateStatusMock.mockResolvedValueOnce(fresh);
		await refreshUpdateStatus(true, true);
		resolve(stableStatus({ update_available: false, cached: true }));
		await older;
		expect(get(updateStatus)).toEqual(fresh);
		expect(get(updateChecking)).toBe(false);
	});

	it('keeps a failed recheck visible even if there is no cached offer', async () => {
		const reason = 'The update server is offline.';
		getUpdateStatusMock.mockResolvedValue(stableStatus({ update_available: false, fetch_failed: true, reason }));
		await runUpdate();
		expect(get(updateProgress)).toMatchObject({ step: 0, failed: true, error: reason });
		expect(applyUpdateMock).not.toHaveBeenCalled();
	});
});

describe('runUpdate', () => {
	it('only verifies after the update is installed but a manual restart is needed', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue({ ...APPLIED, status: 'failed', restart_pending: false, reason: 'Restart manually.' });
		await runUpdate();
		expect(get(updateProgress)).toMatchObject({ step: 2, failed: true, error: 'Restart manually.' });
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		vi.useFakeTimers();
		const reload = vi.fn();
		const retry = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(10_000);
		await retry;
		expect(applyUpdateMock).toHaveBeenCalledTimes(1);
		expect(reload).toHaveBeenCalledOnce();
	});

	it('walks Download, Install, Restart, Back online and reloads', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockResolvedValue(NEW);
		checkHealthMock.mockResolvedValue({ status: 'ok' });
		const reload = vi.fn();

		const run = runUpdate(reload);
		await vi.runAllTimersAsync();
		await run;
		await vi.runAllTimersAsync();

		expect(getUpdateStatusMock).toHaveBeenCalledWith(true);
		expect(checkHealthMock).not.toHaveBeenCalled();
		expect(applyUpdateMock).toHaveBeenCalledWith(false, {
			current_sha: OLD.boot_sha, target_sha: NEW.boot_sha, target_version: '0.2.0',
			channel: 'stable', install_id: OLD.install_id, target_remote: 'origin', target_branch: 'main',
		});
		expect(get(updateProgress)).toEqual({ step: 3, failed: false, error: null, done: true });
		expect(reload).toHaveBeenCalledTimes(1);
		const record = readJustUpdated();
		expect(record?.to_version).toBe('0.2.0');
		expect(record?.highlights).toEqual([
			'Weekly releases with notes',
			'The update banner no longer appears for every change',
		]);
		clearJustUpdated();
	});

	it('keeps verifying during a slow existing-profile migration', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockRejectedValue(new Error('migration in progress'));
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(10 * 60_000);
		expect(get(updateProgress)).toMatchObject({ step: 2, failed: false, done: false });
		expect(readJustUpdated()).toBeNull();
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		await vi.advanceTimersByTimeAsync(4000);
		await run;
		expect(reload).toHaveBeenCalledOnce();
		expect(readJustUpdated()?.to_version).toBe(NEW.version);
	});

	it('continues an acknowledged restart when the dashboard reloads during migration', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockRejectedValue(new Error('migration in progress'));
		void runUpdate(vi.fn());
		await vi.advanceTimersByTimeAsync(10 * 60_000);
		vi.clearAllTimers();
		vi.resetModules();

		const restored = await import('../lib/stores/updateStatus');
		const resume = restored.runScheduledUpdateCheck();
		await vi.advanceTimersByTimeAsync(10 * 60_000);
		expect(get(restored.updateProgress)).toMatchObject({ step: 2, failed: false, done: false });
		expect(restored.readJustUpdated()).toBeNull();
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		await vi.advanceTimersByTimeAsync(2000);
		await resume;
		expect(restored.readJustUpdated()?.to_version).toBe(NEW.version);
		expect(applyUpdateMock).toHaveBeenCalledOnce();
		vi.clearAllTimers();
	});

	it.each([
		{ offset: -10 * 60_000, verify: true },
		{ offset: -RESTART_DEADLINE_MS, verify: false },
		{ offset: 60_000, verify: false },
	])('recovers a v1.2.0 restart receipt from $offset milliseconds ago only within its time window', async ({ offset, verify }) => {
		vi.useFakeTimers();
		localStorage.setItem('forven.update.pending_restart', JSON.stringify({
			original: { ...OLD, version: '1.2.0' },
			target: NEW.boot_sha,
			record: { from_version: '1.2.0', to_version: NEW.version, channel: 'stable', at: Date.now() + offset, highlights: [] },
		}));
		getUpdateRuntimeMock.mockResolvedValue(NEW);

		await runScheduledUpdateCheck();

		expect(getUpdateRuntimeMock).toHaveBeenCalledTimes(verify ? 1 : 0);
		expect(readJustUpdated()?.to_version).toBe(verify ? NEW.version : undefined);
		expect(get(updateProgress)).toMatchObject({ failed: !verify });
		expect(applyUpdateMock).not.toHaveBeenCalled();
		vi.clearAllTimers();
	});

	it.each([
		['original worker', OLD],
		['another old worker', { ...OLD, boot_id: 'another' }],
		['same boot after a fast-forward', { ...NEW, boot_id: OLD.boot_id }],
		['wrong installation', { ...NEW, install_id: 'another' }],
		['wrong stable version', { ...NEW, version: '0.1.34' }],
		['abbreviated SHA', { ...NEW, boot_sha: RELEASE.sha_short }],
		['generic health', { status: 'ok' }],
		['unavailable boot identity', { ...NEW, boot_id: null }],
	])('never announces success against %s, including after a connection failure', async (_, response) => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(response);
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(RESTART_DEADLINE_MS);
		expect(get(updateProgress)).toMatchObject({ step: 2, done: false, failed: true });
		expect(get(updateProgress)?.error).toMatch(/verify/i);
		expect(readJustUpdated()).toBeNull();
		expect(reload).not.toHaveBeenCalled();
		await run;
	});

	it('retains failed verification over a reload, then retries without reapplying', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValue(OLD);
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(RESTART_DEADLINE_MS);
		await run;
		expect(readJustUpdated()).toBeNull();
		updateProgress.set(null);
		updateStatus.set(null);
		await runScheduledUpdateCheck();
		expect(get(updateProgress)).toMatchObject({ step: 2, failed: true });
		render(UpdatePill);
		expect(target.querySelector('[data-testid="update-pill"]')?.textContent).toContain('Restart unverified');
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		const retry = runUpdate(reload);
		await vi.runAllTimersAsync();
		await retry;
		expect(applyUpdateMock).toHaveBeenCalledTimes(1);
		expect(getUpdateStatusMock).toHaveBeenCalledTimes(1);
		expect(readJustUpdated()?.to_version).toBe('0.2.0');
		expect(reload).toHaveBeenCalledTimes(1);
	});

	it('requires the exact boot commit on latest even without a release version', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus({ channel: 'latest', target_version: null }));
		applyUpdateMock.mockResolvedValue({ ...APPLIED, to_version: null });
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockResolvedValueOnce({ ...OLD, boot_id: 'old-peer' })
			.mockResolvedValue({ ...NEW, version: null });
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.runAllTimersAsync();
		await run;
		expect(getUpdateRuntimeMock).toHaveBeenCalledTimes(3);
		expect(reload).toHaveBeenCalledTimes(1);
		expect(readJustUpdated()?.channel).toBe('latest');
	});

	it.each([
		{ target_sha: 'd'.repeat(40) }, { current_sha: 'e'.repeat(40) }, { channel: 'latest' as const },
		{ install_id: 'other' }, { target_version: '0.3.0' }, { target_branch: 'next' }, { target_remote: 'other' },
	])('requires a new review when refreshing changes the offer %o', async (change) => {
		updateStatus.set(stableStatus());
		getUpdateStatusMock.mockResolvedValue(stableStatus(change));
		applyUpdateMock.mockResolvedValue({ status: 'blocked' });
		await runUpdate(vi.fn());
		expect(get(updateProgress)).toMatchObject({ step: 0, failed: true });
		expect(applyUpdateMock).not.toHaveBeenCalled();
	});

	it('refuses a different installation even at the same commit', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		getUpdateRuntimeMock.mockResolvedValue({ ...OLD, install_id: 'another' });
		await runUpdate(vi.fn());
		expect(applyUpdateMock).not.toHaveBeenCalled();
		expect(get(updateProgress)).toMatchObject({ step: 1, failed: true });
	});

	it('refuses an install when checkout and boot differ', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		await runUpdate(vi.fn());
		expect(applyUpdateMock).not.toHaveBeenCalled();
		expect(get(updateProgress)).toMatchObject({ failed: true, done: false });
	});

	it('does not accept a different install result', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue({ ...APPLIED, to_sha: 'd'.repeat(40) });
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockResolvedValue(NEW);
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.runAllTimersAsync();
		await run;
		expect(get(updateProgress)).toMatchObject({ failed: true, done: false });
		expect(reload).not.toHaveBeenCalled();
		expect(readJustUpdated()).toBeNull();
	});

	it('preserves the original target after a lost reply and a full store reload', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockRejectedValue(new Error('lost reply'));
		const reload = vi.fn();
		await runUpdate(reload);
		expect(get(updateProgress)).toMatchObject({ step: 2, failed: true });
		expect(readJustUpdated()).toBeNull();

		vi.resetModules();
		const restored = await import('../lib/stores/updateStatus');
		await restored.runScheduledUpdateCheck();
		expect(get(restored.updateProgress)).toMatchObject({ step: 2, failed: true });
		expect(get(restored.updatePanelOpen)).toBe(true);
		vi.useFakeTimers();
		getUpdateRuntimeMock.mockResolvedValue(NEW);
		const retry = restored.runUpdate(reload);
		await vi.runAllTimersAsync();
		await retry;
		expect(reload).toHaveBeenCalledTimes(1);
		expect(applyUpdateMock).toHaveBeenCalledTimes(1);
		expect(restored.readJustUpdated()?.to_version).toBe('0.2.0');
	});

	it('stops a hung verification at the deadline and ignores a late healthy response', async () => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		let respond!: (runtime: typeof NEW) => void;
		const stalled = new Promise<typeof NEW>((resolve) => { respond = resolve; });
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockReturnValue(stalled);
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(RESTART_DEADLINE_MS);
		await run;
		respond(NEW);
		await vi.runAllTimersAsync();
		expect(get(updateProgress)).toMatchObject({ step: 2, failed: true, done: false });
		expect(readJustUpdated()).toBeNull();
		expect(reload).not.toHaveBeenCalled();
	});

	it('still stops at the scheduled verification deadline after the clock moves backwards', async () => {
		vi.useFakeTimers();
		const start = Date.now();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockReturnValue(new Promise(() => {}));
		const reload = vi.fn();
		const run = runUpdate(reload);
		await vi.advanceTimersByTimeAsync(1000);
		vi.setSystemTime(start - 10 * 60_000);
		await vi.advanceTimersByTimeAsync(RESTART_DEADLINE_MS - 1000);

		expect(get(updateProgress)).toMatchObject({ step: 2, failed: true });
		await run;
		expect(reload).not.toHaveBeenCalled();
		expect(applyUpdateMock).toHaveBeenCalledOnce();
	});

	it('shows a rejected installation instead of claiming a restart was requested', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockRejectedValue(new ApiError(403, 'Operator access required'));
		await runUpdate(vi.fn());
		expect(get(updateProgress)).toEqual({
			step: 1, failed: true, done: false, error: 'Operator access required',
		});
		expect(readJustUpdated()).toBeNull();
	});

	it('stops on Install with the reason when the update is refused', async () => {
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue({
			status: 'failed',
			restart_pending: false,
			reason: 'error: untracked file would be overwritten',
		});

		await runUpdate(vi.fn());

		expect(get(updateProgress)).toEqual({
			step: 1,
			failed: true,
			error: 'error: untracked file would be overwritten',
			done: false,
		});
	});

	it('stops on Download when local changes block the update', async () => {
		getUpdateStatusMock.mockResolvedValue(
			stableStatus({ can_apply: false, blocked_reason: 'This copy has uncommitted changes.' }),
		);

		await runUpdate(vi.fn());

		expect(applyUpdateMock).not.toHaveBeenCalled();
		expect(get(updateProgress)?.step).toBe(0);
		expect(get(updateProgress)?.error).toBe('This copy has uncommitted changes.');
	});
});

describe('UpdatePill', () => {
	it('names the release and opens the panel', () => {
		updateStatus.set(stableStatus());
		render(UpdatePill);

		const pill = target.querySelector('[data-testid="update-pill"]') as HTMLButtonElement;
		expect(pill.textContent).toContain('v0.2.0 available');
		pill.click();
		expect(get(updatePanelOpen)).toBe(true);
	});

	it('hides after Remind me tomorrow, but never for an urgent release', () => {
		updateStatus.set(stableStatus());
		render(UpdatePill);
		snoozeUpdate();
		flushSync();
		expect(target.querySelector('[data-testid="update-pill"]')).toBeNull();

		updateStatus.set(stableStatus({ urgent: true }));
		flushSync();
		const pill = target.querySelector('[data-testid="update-pill"]');
		expect(pill?.textContent).toContain('Urgent');
	});

	it('counts changes on the Latest channel', () => {
		updateStatus.set(
			stableStatus({ channel: 'latest', target_version: null, behind: 3, pending_releases: [], pending_commits: ['a', 'b', 'c'] }),
		);
		render(UpdatePill);
		expect(target.textContent).toContain('3 new changes');
	});
});

describe('AfterUpdateCard', () => {
	it.each([
		{ verdict: 'current revision', runtime: NEW, visible: true },
		{ verdict: 'rolled-back revision', runtime: OLD, visible: false },
		{ verdict: 'another installation', runtime: { ...NEW, install_id: 'different' }, visible: false },
		{ verdict: 'incorrect stable version', runtime: { ...NEW, version: OLD.version }, visible: false },
		{ verdict: 'lost operator access', runtime: new ApiError(403, 'Operator access required'), visible: false },
	])('shows a verified update receipt only for the current installation and revision ($verdict)', async ({ runtime, visible }) => {
		vi.useFakeTimers();
		getUpdateStatusMock.mockResolvedValue(stableStatus());
		applyUpdateMock.mockResolvedValue(APPLIED);
		getUpdateRuntimeMock.mockResolvedValueOnce(OLD).mockResolvedValue(NEW);
		await runUpdate(vi.fn());
		expect(readJustUpdated()).toMatchObject({ install_id: NEW.install_id, boot_sha: NEW.boot_sha });
		vi.clearAllTimers();
		if (runtime instanceof Error) getUpdateRuntimeMock.mockRejectedValue(runtime);
		else getUpdateRuntimeMock.mockResolvedValue(runtime);
		render(AfterUpdateCard);
		await flush();

		const card = target.querySelector('[data-testid="after-update-card"]');
		expect(Boolean(card)).toBe(visible);
		if (visible) expect(card?.textContent).toContain(NEW.version);
		expect(getUpdateRuntimeMock).toHaveBeenCalledTimes(3);
	});

	it('suppresses a legacy success receipt with no installation identity', async () => {
		localStorage.setItem('forven.update.verified_update', JSON.stringify({
			channel: 'stable', to_version: NEW.version, at: Date.now(), highlights: [],
		}));

		render(AfterUpdateCard);
		await flush();

		expect(target.querySelector('[data-testid="after-update-card"]')).toBeNull();
		expect(getUpdateRuntimeMock).not.toHaveBeenCalled();
	});
});

describe('WhatsNewPanel', () => {
	it('shows the release notes grouped by section with Update now', async () => {
		updateStatus.set(stableStatus());
		updatePanelOpen.set(true);
		render(WhatsNewPanel);
		await flush();

		const panel = document.querySelector('[data-testid="whats-new-panel"]') as HTMLElement;
		expect(panel.textContent).toContain('Forven 0.2.0');
		expect(panel.textContent).toContain("You're on 0.1.34");
		expect(panel.textContent).toContain('New');
		expect(panel.textContent).toContain('Weekly releases with notes');
		expect(panel.textContent).toContain('Fixes');
		const buttons = Array.from(panel.querySelectorAll('button')).map((b) => b.textContent?.trim());
		expect(buttons).toContain('Update now');
		expect(buttons).toContain('Remind me tomorrow');
	});

	it('keeps verification failure visible when the checkout already reports current', async () => {
		updateStatus.set(stableStatus({ update_available: false }));
		updateProgress.set({ step: 2, failed: true, error: 'Check the launcher logs.', done: false });
		updatePanelOpen.set(true);
		render(UpdatePanel);
		render(WhatsNewPanel);
		await flush();
		const settings = target.querySelector('[data-testid="updates-card"]');
		expect(settings?.textContent).toContain('Check the launcher logs.');
		expect(settings?.textContent).toContain('Review update');
		expect(settings?.textContent).not.toContain('Up to date');
		expect(target.querySelector('#whats-new-title')?.textContent).toContain('Restart unverified');
	});

	it('shows the failed step and a Retry button', async () => {
		updateStatus.set(stableStatus());
		updateProgress.set({ step: 2, failed: true, error: "Forven didn't come back after restarting.", done: false });
		updatePanelOpen.set(true);
		render(WhatsNewPanel);
		await flush();

		const panel = document.querySelector('[data-testid="whats-new-panel"]') as HTMLElement;
		expect(panel.textContent).toContain("Forven didn't come back after restarting.");
		expect(panel.querySelector('[aria-label="Update progress"]')?.textContent).toContain('(failed)');
		const buttons = Array.from(panel.querySelectorAll('button')).map((b) => b.textContent?.trim());
		expect(buttons).toContain('Retry');
	});
});
