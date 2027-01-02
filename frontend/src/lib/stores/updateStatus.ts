/**
 * Shared self-update state. The top-bar update pill, the "What's new" panel,
 * the urgent banner and Settings → System → Updates all read/drive this, so a
 * check or an update in one place shows in the others.
 */

import { writable, derived, get } from 'svelte/store';
import { ApiError } from '$lib/api/core';
import {
	getUpdateStatus,
	getUpdateRuntime,
	type UpdateRuntime,
	type UpdateReview,
	applyUpdate,
	setUpdateChannel,
	type UpdateStatus,
	type UpdateChannel,
} from '$lib/api/updates';

export const updateStatus = writable<UpdateStatus | null>(null);
export const updateChecking = writable(false);
export const updateError = writable<string | null>(null);
/** The "What's new" side panel. */
export const updatePanelOpen = writable(false);

/** The four steps an update walks through, in order. */
export const UPDATE_STEPS = ['Download', 'Install', 'Restart', 'Back online'] as const;

export interface UpdateProgress {
	/** Index into UPDATE_STEPS of the step running (or the one that failed). */
	step: number;
	failed: boolean;
	error: string | null;
	/** Every step finished; the page is about to reload. */
	done: boolean;
}

/** Null when no update is running. */
export const updateProgress = writable<UpdateProgress | null>(null);

export const updateBusy = derived(updateProgress, ($p) => $p != null && !$p.failed);

let lastCheckAt = 0;
let checkSequence = 0;
const RECHECK_COOLDOWN_MS = 15_000;
const DAY_MS = 24 * 60 * 60 * 1000;
const LAST_REMOTE_CHECK_KEY = 'forven.update.last_remote_check';
const SNOOZE_KEY = 'forven.update.snooze';
const JUST_UPDATED_KEY = 'forven.update.verified_update';
// Allow the supervisors' 35-minute startup grace and a final HTTP probe.
const RESTART_VERIFY_MS = 36 * 60_000;
const reloadPage = () => window.location.reload();

function storageGet(key: string): string | null {
	try {
		return localStorage.getItem(key);
	} catch {
		return null;
	}
}

function storageSet(key: string, value: string): void {
	try {
		localStorage.setItem(key, value);
	} catch {
		// Storage unavailable (private window, blocked site data): the feature
		// still works for this page view, it just isn't remembered.
	}
}

function storageRemove(key: string): void {
	try {
		localStorage.removeItem(key);
	} catch {
		// See storageSet.
	}
}

/**
 * Refresh the cached update status.
 * @param fetchRemote hit the remote (default) or compare against the last download.
 * @param force bypass the cooldown that de-dupes rapid/automatic checks.
 */
export async function refreshUpdateStatus(fetchRemote = true, force = false): Promise<UpdateStatus | null> {
	const now = Date.now();
	if (get(updateBusy) || (!force && now - lastCheckAt < RECHECK_COOLDOWN_MS)) {
		return null;
	}
	const sequence = ++checkSequence;
	lastCheckAt = now;
	updateChecking.set(true);
	updateError.set(null);
	try {
		const status = await getUpdateStatus(fetchRemote);
		if (sequence !== checkSequence) return null;
		if (fetchRemote && status.supported && !status.cached && !status.fetch_failed && !status.blocked_reason) {
			storageSet(LAST_REMOTE_CHECK_KEY, String(Date.now()));
		}
		updateStatus.set(status);
		return status;
	} catch (e) {
		if (sequence !== checkSequence) return null;
		updateError.set(e instanceof Error ? e.message : 'Update check failed');
		return null;
	} finally {
		if (sequence === checkSequence) updateChecking.set(false);
	}
}

/**
 * The automatic check: download from the update server at most once a day,
 * otherwise just compare against what was last downloaded (no network).
 */
export function runScheduledUpdateCheck(): Promise<UpdateStatus | null> {
	if (get(updateBusy) || get(updateChecking)) return Promise.resolve(null);
	const pending = get(updateProgress) ? null : restoreRestart();
	if (pending) {
		updatePanelOpen.set(true);
		const now = Date.now();
		// v1.2.0 saved the original attempt time without a separate verification deadline.
		const savedDeadline = pending.verifyUntil === undefined
			? pending.record.at + RESTART_VERIFY_MS : pending.verifyUntil;
		const deadline = Math.min(savedDeadline, now + RESTART_VERIFY_MS);
		if (pending.record.at <= now && Number.isFinite(savedDeadline) && deadline > now) {
			return finishRestart(pending, reloadPage, deadline).then(() => null);
		}
		failStep(2, 'Restart verification was interrupted. Retry to check the running backend.');
		return Promise.resolve(null);
	}
	const last = Number(storageGet(LAST_REMOTE_CHECK_KEY) ?? 0);
	const due = !Number.isFinite(last) || last <= 0 || last > Date.now() || Date.now() - last >= DAY_MS;
	return refreshUpdateStatus(due, true);
}

export async function changeUpdateChannel(channel: UpdateChannel): Promise<void> {
	updateError.set(null);
	try {
		await setUpdateChannel(channel);
	} catch (e) {
		updateError.set(e instanceof Error ? e.message : 'Could not change the update channel');
		return;
	}
	await refreshUpdateStatus(false, true);
}

/** What identifies "this" update, so a snooze or a newer update can be told apart. */
export function updateKey(status: UpdateStatus | null): string | null {
	if (!status?.update_available) return null;
	return status.target_version ?? status.target_sha ?? null;
}

function readSnoozeUntil(key: string | null): number {
	if (!key) return 0;
	try {
		const raw = JSON.parse(storageGet(SNOOZE_KEY) ?? 'null');
		return raw && raw.key === key ? Number(raw.until) || 0 : 0;
	} catch {
		return 0;
	}
}

const snoozeTick = writable(0);

/** True while "Remind me tomorrow" hides this update. Urgent updates never hide. */
export const updateSnoozed = derived([updateStatus, snoozeTick], ([$status]) => {
	if (!$status?.update_available || $status.urgent) return false;
	return readSnoozeUntil(updateKey($status)) > Date.now();
});

export function snoozeUpdate(): void {
	const key = updateKey(get(updateStatus));
	if (!key) return;
	storageSet(SNOOZE_KEY, JSON.stringify({ key, until: Date.now() + DAY_MS }));
	snoozeTick.update((n) => n + 1);
	updatePanelOpen.set(false);
}

export interface JustUpdated {
	from_version?: string;
	to_version?: string | null;
	channel: UpdateChannel;
	/** The top changes, for the "You're on …" card. */
	highlights: string[];
	at: number;
}

interface VerifiedUpdate extends JustUpdated {
	install_id: string;
	boot_sha: string;
}

export function readJustUpdated(): VerifiedUpdate | null {
	try {
		const raw = JSON.parse(storageGet(JUST_UPDATED_KEY) ?? 'null') as VerifiedUpdate | null;
		const elapsed = raw ? Date.now() - raw.at : NaN;
		if (!raw || !Number.isFinite(raw.at) || elapsed < 0 || elapsed >= DAY_MS ||
			typeof raw.install_id !== 'string' || !raw.install_id.trim() ||
			typeof raw.boot_sha !== 'string' || !FULL_SHA.test(raw.boot_sha) || !Array.isArray(raw.highlights) ||
			(raw.channel !== 'latest' && (raw.channel !== 'stable' || typeof raw.to_version !== 'string' || !raw.to_version.trim()))) {
			return null;
		}
		return raw;
	} catch {
		return null;
	}
}

export async function readCurrentUpdateReceipt(): Promise<JustUpdated | null> {
	const record = readJustUpdated();
	if (!record) return null;
	const runtime = await getUpdateRuntime().catch(() => null);
	return runtime && validBoot(runtime) && runtime.install_id === record.install_id
		&& runtime.boot_sha === record.boot_sha && (record.channel === 'latest' || runtime.version === record.to_version)
		? record : null;
}

export function clearJustUpdated(): void {
	storageRemove(JUST_UPDATED_KEY);
}

function highlightsOf(status: UpdateStatus): string[] {
	const fromReleases = (status.pending_releases ?? []).flatMap((r) => r.sections.flatMap((s) => s.items));
	const items = fromReleases.length > 0 ? fromReleases : (status.pending_commits ?? []);
	return items.slice(0, 3);
}

interface PendingRestart {
	original: UpdateRuntime;
	target: string;
	record: JustUpdated;
	/** Set when restart verification starts, so a dashboard reload can continue it. */
	verifyUntil?: number;
}

const PENDING_KEY = 'forven.update.pending_restart';
const FULL_SHA = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
let pendingRestart: PendingRestart | null = null;

function rememberRestart(pending: PendingRestart | null): void {
	pendingRestart = pending;
	if (pending) storageSet(PENDING_KEY, JSON.stringify(pending));
	else storageRemove(PENDING_KEY);
}

function validBoot(runtime: UpdateRuntime): boolean {
	return typeof runtime?.boot_id === 'string' && runtime.boot_id.trim() !== '' &&
		typeof runtime.install_id === 'string' && runtime.install_id.trim() !== '' &&
		typeof runtime.boot_sha === 'string' && FULL_SHA.test(runtime.boot_sha);
}

function restoreRestart(): PendingRestart | null {
	if (pendingRestart) return pendingRestart;
	try {
		const saved = JSON.parse(storageGet(PENDING_KEY) ?? 'null') as PendingRestart | null;
		if (saved && validBoot(saved.original) && typeof saved.target === 'string' && FULL_SHA.test(saved.target) &&
			saved.target !== saved.original.boot_sha && Number.isFinite(saved.record.at) &&
			Date.now() - saved.record.at < DAY_MS && Array.isArray(saved.record.highlights) &&
			(saved.record.channel === 'latest' || (saved.record.channel === 'stable' &&
				typeof saved.record.to_version === 'string' && saved.record.to_version.trim()))) {
			pendingRestart = saved;
		}
	} catch {
		// A damaged record cannot establish a restart.
	}
	return pendingRestart;
}

async function waitForBackendRestart(pending: PendingRestart, deadline: number): Promise<UpdateRuntime | null> {
	// Bound even a request still waiting for a slot in the shared HTTP client.
	let timer: ReturnType<typeof setTimeout>;
	let timedOut = false;
	const expired = new Promise<null>((resolve) => {
		timer = setTimeout(() => {
			timedOut = true;
			resolve(null);
		}, Math.max(0, deadline - Date.now()));
	});
	try {
		while (!timedOut && Date.now() < deadline) {
			const runtime = await Promise.race([getUpdateRuntime().catch(() => null), expired]);
			if (timedOut || Date.now() >= deadline) return null;
			if (runtime && validBoot(runtime) && runtime.install_id === pending.original.install_id &&
				runtime.boot_id !== pending.original.boot_id && runtime.boot_sha === pending.target &&
				(pending.record.channel === 'latest' || runtime.version === pending.record.to_version)) {
				return runtime;
			}
			const nextProbe = new Promise((resolve) => setTimeout(resolve, Math.min(2000, deadline - Date.now())));
			await Promise.race([nextProbe, expired]);
		}
		return null;
	} finally {
		clearTimeout(timer!);
	}
}

function failStep(step: number, error: string): void {
	updateProgress.set({ step, failed: true, error, done: false });
}

function reviewOf(status: UpdateStatus): UpdateReview | null {
	const { install_id, current_sha, target_sha, target_version, channel, target_remote, target_branch } = status;
	if (!install_id || !current_sha || !target_sha || !target_remote || !target_branch) return null;
	return { install_id, current_sha, target_sha, target_version: target_version ?? null, channel, target_remote, target_branch };
}

/**
 * Download → Install → Restart → Back online. Each step shows in
 * `updateProgress`; a failure stops on that step with its reason so the UI can
 * offer Retry. Reloads the page once the new backend is up.
 */
export async function runUpdate(reload: () => void = reloadPage): Promise<void> {
	if (get(updateBusy)) return;
	// A previously scheduled check must not overwrite the operator's reviewed offer.
	checkSequence++;
	updateChecking.set(false);
	updateError.set(null);

	const retry = restoreRestart();
	if (retry) {
		await finishRestart(retry, reload);
		return;
	}

	updateProgress.set({ step: 0, failed: false, error: null, done: false });
	const shown = get(updateStatus);
	let status: UpdateStatus;
	try {
		status = await getUpdateStatus(true);
		updateStatus.set(status);
	} catch (e) {
		failStep(0, e instanceof Error ? e.message : "Couldn't reach the update server.");
		return;
	}
	if (status.fetch_failed || status.cached || !status.supported || (status.blocked_reason && !status.update_available)) {
		failStep(0, status.reason || status.blocked_reason || 'Could not verify this update. Check again.');
		return;
	}
	const review = reviewOf(status);
	if (shown?.update_available && JSON.stringify(reviewOf(shown)) !== JSON.stringify(review)) {
		failStep(0, 'The update changed. Review the new details before installing.');
		return;
	}
	if (!status.update_available) {
		updateProgress.set(null);
		return;
	}
	if (!status.can_apply) {
		failStep(0, status.blocked_reason || status.reason || "This update can't be installed from the app.");
		return;
	}

	updateProgress.set({ step: 1, failed: false, error: null, done: false });
	let original: UpdateRuntime;
	try {
		original = await getUpdateRuntime();
	} catch {
		failStep(1, 'Could not identify the running backend. Check the launcher and try again.');
		return;
	}
	if (!review || !validBoot(original) || original.install_id !== review.install_id ||
		original.boot_sha !== status.current_sha ||
		!status.target_sha || !FULL_SHA.test(status.target_sha) || status.target_sha === original.boot_sha ||
		(status.channel === 'stable' && !status.target_version)) {
		failStep(1, 'Could not verify the running revision against the checkout. Check the launcher and try again.');
		return;
	}

	// Save the expectation before the POST. The supervisor can restart the API
	// before it sends its reply, or the frontend can reload during the update.
	const pending: PendingRestart = {
		original,
		target: status.target_sha,
		// An unacknowledged current request stays available for a verification-only Retry.
		verifyUntil: 0,
		record: {
			from_version: status.current_version,
			to_version: status.target_version ?? null,
			channel: status.channel,
			highlights: highlightsOf(status),
			at: Date.now(),
		},
	};
	clearJustUpdated();
	rememberRestart(pending);
	try {
		const result = await applyUpdate(false, review);
		if (result.status === 'failed' && result.from_sha === original.boot_sha && result.to_sha === pending.target) {
			// The merge succeeded, but the supervisor could not be notified.
			failStep(2, result.reason || 'Restart Forven manually, then retry verification.');
			return;
		}
		if (result.status !== 'updated') {
			rememberRestart(null);
			failStep(1, result.reason || 'The update could not be installed.');
			return;
		}
		if (!result.restart_pending || result.from_sha !== original.boot_sha || result.to_sha !== pending.target ||
			(status.channel === 'stable' && result.to_version !== pending.record.to_version)) {
			rememberRestart(null);
			failStep(1, 'The installation result did not match the requested update. Check the launcher logs.');
			return;
		}
	} catch (error) {
		if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
			rememberRestart(null);
			failStep(1, error.message);
			return;
		}
		failStep(2, 'The install response was lost. Retry to verify the restart without installing again.');
		return;
	}
	await finishRestart(pending, reload);
}

async function finishRestart(pending: PendingRestart, reload: () => void, deadline = Date.now() + RESTART_VERIFY_MS): Promise<void> {
	rememberRestart({ ...pending, verifyUntil: deadline });
	updateProgress.set({ step: 2, failed: false, error: null, done: false });
	const runtime = await waitForBackendRestart(pending, deadline);
	if (!runtime) {
		failStep(2, 'Could not verify the new backend after restarting. Check the launcher logs, then retry.');
		return;
	}

	rememberRestart(null);
	storageSet(JUST_UPDATED_KEY, JSON.stringify({
		...pending.record, at: Date.now(), install_id: runtime.install_id, boot_sha: runtime.boot_sha,
	}));
	updateProgress.set({ step: 3, failed: false, error: null, done: true });
	setTimeout(reload, 800);
}

/** Explicitly dismiss a failed run, including any pending restart check. */
export function dismissUpdateProgress(): void {
	if (get(updateProgress)?.failed) {
		rememberRestart(null);
		updateProgress.set(null);
	}
}
