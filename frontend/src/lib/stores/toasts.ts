/**
 * Notification Center store.
 *
 * All in-app notifications live here and are displayed in the top-right
 * Notification Center (scrollable list with single and bulk dismissal).
 *
 * Two ways in:
 *  - addToast(): feedback for something the operator just did ("Settings
 *    saved", "Start failed: …"). Always recorded — muting notifications never
 *    hides the answer to your own click.
 *  - notify(): an event notification (a fill, an approval, a system alert).
 *    Recorded only if its catalog category has in-app notifications switched
 *    on (Settings → Notifications) and notifications are not snoozed. Critical
 *    safety alerts get through a snooze.
 *
 * Repeats of an undismissed notification fold into it ("×3") and bubble to the
 * top instead of flooding the list. History is bounded at MAX_NOTIFICATIONS
 * and persisted in localStorage so reloads don't lose sent notifications.
 */
import { get, writable } from 'svelte/store';
import {
	acknowledgeNotification,
	acknowledgeNotifications,
	getNotificationFeed,
	type ForvenNotification,
} from '$lib/api';
import { ApiError } from '$lib/api/core';
import { triggerHeartbeat } from '$lib/stores/heartbeat';
import { notificationPrefs, popupEnabled } from '$lib/stores/notificationPrefs';

export type ToastType = 'success' | 'error' | 'warning' | 'info';

export interface ToastItem {
	id: string;
	message: string;
	type: ToastType;
	href?: string;
	duration: number;
	/** Second line: strategy, reason, … */
	detail?: string;
	/** Notification catalog category (event notifications only). */
	category?: string;
	/** Gets past a snooze and is never evicted first when the history cap is hit. */
	critical?: boolean;
	/** Signed P&L fraction of a closed trade, drawn as a colored chip. */
	pnlPct?: number | null;
	/** How many identical notifications this entry stands for. */
	repeat: number;
	createdAt: number;
	/** Backend SQLite notification id, when backed by /api/notifications. */
	backendId?: number;
	ackToken?: string;
	fromFeed?: boolean;
}

export interface NotifyInput {
	category: string;
	message: string;
	type?: ToastType;
	detail?: string;
	href?: string;
	pnlPct?: number | null;
	critical?: boolean;
	duration?: number;
	backendId?: number;
	ackToken?: string;
	backendScope?: string;
}

export const MAX_NOTIFICATIONS = 200;
const DEFAULT_NOTIFY_MS = 6_000;
const CRITICAL_NOTIFY_MS = 15_000;
const SNOOZE_STORAGE_KEY = 'forven.notifications.snoozeUntil';
const NOTIFICATION_STORAGE_ID = 'forven.notifications.items_v1';

const BACKEND_CATEGORY_ROUTE: Record<string, string> = {
	live_order_failure: '/live-trades',
	live_entry_blocked: '/live-trades',
	risk_alerts: '/risk',
	risk_halt: '/risk',
	pipeline_transition: '/pipeline',
	test: '/settings#notifications',
};

type StoredNotices = { scope: string | null; items: ToastItem[] };

function nonemptyString(value: unknown): string | null {
	return typeof value === 'string' && value.trim() ? value : null;
}

function loadStoredItems(): StoredNotices {
	const empty: StoredNotices = { scope: null, items: [] };
	if (typeof window === 'undefined') return empty;
	try {
		const raw = window.localStorage.getItem(NOTIFICATION_STORAGE_ID);
		if (!raw) return empty;
		const parsed = JSON.parse(raw);
		const scope = nonemptyString(parsed?.scope);
		const saved = Array.isArray(parsed) ? parsed : parsed?.items;
		if (!Array.isArray(saved)) return empty;
		const items = saved
			.filter(
				(item): item is ToastItem =>
					Boolean(
						item &&
							typeof item === 'object' &&
							typeof item.id === 'string' &&
							typeof item.message === 'string' &&
							typeof item.createdAt === 'number',
					),
			)
			.filter(item => item.backendId === undefined && (scope || !item.category))
			.slice(0, MAX_NOTIFICATIONS);
		return { scope, items };
	} catch {
		return empty;
	}
}

let savedNotices = loadStoredItems();
let notificationScope: string | null = null;
let connectionRevision = 0;

function saveStoredItems(items: ToastItem[]): void {
	if (typeof window === 'undefined') return;
	if (!notificationScope && savedNotices.scope) return;
	const browserItems = items.filter(item => item.backendId === undefined && (notificationScope || !item.category));
	try {
		if (browserItems.length === 0) window.localStorage.removeItem(NOTIFICATION_STORAGE_ID);
		else window.localStorage.setItem(NOTIFICATION_STORAGE_ID, JSON.stringify({
			scope: notificationScope, items: browserItems.slice(0, MAX_NOTIFICATIONS),
		}));
	} catch {
		// Storage full or blocked: notifications still hold for this session.
	}
}

export const toasts = writable<ToastItem[]>(savedNotices.scope ? [] : savedNotices.items);

toasts.subscribe((items) => {
	saveStoredItems(items);
});

function loadSnooze(): number {
	if (typeof window === 'undefined') return 0;
	try {
		const stored = Number(window.localStorage.getItem(SNOOZE_STORAGE_KEY) ?? 0);
		return Number.isFinite(stored) && stored > Date.now() ? stored : 0;
	} catch {
		return 0;
	}
}

/** Notifications are snoozed until this epoch-ms (0 = not snoozed). Survives reloads. */
export const snoozeUntil = writable<number>(loadSnooze());

snoozeUntil.subscribe((until) => {
	if (typeof window === 'undefined') return;
	try {
		if (until > Date.now()) window.localStorage.setItem(SNOOZE_STORAGE_KEY, String(until));
		else window.localStorage.removeItem(SNOOZE_STORAGE_KEY);
	} catch {
		// Storage blocked: the snooze still holds for this session.
	}
});

const SNOOZE_OPTIONS = [
	{ label: '15 min', ms: 15 * 60 * 1000 },
	{ label: '1 hour', ms: 60 * 60 * 1000 },
	{ label: '4 hours', ms: 4 * 60 * 60 * 1000 },
	{ label: '24 hours', ms: 24 * 60 * 60 * 1000 },
];

export function getSnoozeOptions() {
	return SNOOZE_OPTIONS;
}

export function isSnoozed(): boolean {
	return get(snoozeUntil) > Date.now();
}

export function snoozeNotifications(durationMs: number): void {
	snoozeUntil.set(Date.now() + durationMs);
	// Clear routine event chatter; keep critical alerts and operator action feedback.
	toasts.update((list) => list.filter((toast) => toast.critical || !toast.category));
}

export function clearSnooze(): void {
	snoozeUntil.set(0);
}

let toastCounter = 0;

function trimToCap(list: ToastItem[]): ToastItem[] {
	if (list.length <= MAX_NOTIFICATIONS) return list;
	const next = [...list];
	// Newest-first list: evict the oldest non-critical entry from the tail.
	while (next.length > MAX_NOTIFICATIONS) {
		let dropIndex = -1;
		for (let i = next.length - 1; i >= 0; i -= 1) {
			if (!next[i].critical) {
				dropIndex = i;
				break;
			}
		}
		if (dropIndex < 0) {
			next.pop();
		} else {
			next.splice(dropIndex, 1);
		}
	}
	return next;
}

function pushToast(
	item: Omit<ToastItem, 'id' | 'createdAt' | 'repeat'> & { createdAt?: number },
): string {
	const id = `toast-${++toastCounter}-${Date.now()}`;
	const createdAt = item.createdAt ?? Date.now();
	toasts.update((list) => trimToCap([{ ...item, id, repeat: 1, createdAt }, ...list]));
	return id;
}

/** Feedback for an operator action. Always recorded. */
export function addToast(
	message: string,
	type: ToastType = 'info',
	href?: string,
	duration = 5000,
): string | null {
	return pushToast({ message, type, href, duration });
}

/** An event notification, subject to the operator's in-app switches and snooze. */
export function notify(input: NotifyInput): string | null {
	if (!popupEnabled(get(notificationPrefs), input.category)) return null;
	const critical = Boolean(input.critical);
	if (!critical && isSnoozed()) return null;
	if (input.backendScope && input.backendScope !== notificationScope) {
		void hydrateBackendNotifications().then(() => {
			if (input.backendScope === notificationScope) notify(input);
		});
		return null;
	}

	const current = get(toasts);

	// Deduplicate by backendId if this backend notification is already present.
	if (typeof input.backendId === 'number') {
		const byBackend = current.find((toast) => toast.backendId === input.backendId);
		if (byBackend?.message === input.message && byBackend.detail === input.detail &&
			(!input.ackToken || byBackend.ackToken === input.ackToken)) return byBackend.id;
		if (byBackend?.fromFeed) {
			void hydrateBackendNotifications();
			return byBackend.id;
		}
		if (byBackend) toasts.update(list => list.filter(item => item !== byBackend));
	}

	// Fold an identical undismissed notification into a single row and bubble it to the top.
	const existing = current.find(
		(toast) => toast.category === input.category && toast.message === input.message && toast.detail === input.detail
			&& (toast.backendId === undefined || input.backendId === undefined),
	);
	if (existing) {
		const updated: ToastItem = {
			...existing,
			repeat: existing.repeat + 1,
			createdAt: Date.now(),
			backendId: input.backendId ?? existing.backendId,
			ackToken: input.ackToken ?? existing.ackToken,
		};
		toasts.update((list) => [updated, ...list.filter((toast) => toast.id !== existing.id)]);
		return existing.id;
	}

	return pushToast({
		message: input.message,
		type: input.type ?? 'info',
		href: input.href,
		detail: input.detail,
		category: input.category,
		critical,
		pnlPct: input.pnlPct,
		duration: input.duration ?? (critical ? CRITICAL_NOTIFY_MS : DEFAULT_NOTIFY_MS),
		backendId: input.backendId,
		ackToken: input.ackToken,
	});
}

export const dismissingNotificationIds = writable<Set<number>>(new Set());

function setDismissalPending(ids: number[], pending: boolean): void {
	dismissingNotificationIds.update((current) => {
		const next = new Set(current);
		for (const id of ids) {
			if (pending) next.add(id);
			else next.delete(id);
		}
		return next;
	});
}

export function removeAcknowledgedNotifications(ids: number[], tokens: Record<number, string>): void {
	if (!ids.length) return;
	const confirmed = new Set(ids);
	for (const id of confirmed) {
		const token = tokens[id];
		if (token) acknowledgedDuringHydration?.set(id, token);
	}
	toasts.update(list => list.filter(item => item.backendId === undefined || !confirmed.has(item.backendId)
		|| !tokens[item.backendId] || item.ackToken !== tokens[item.backendId]));
}

async function reviewTokens(items: ToastItem[]): Promise<Record<number, string>> {
	const tokens: Record<number, string> = {};
	const missing = items.filter(item => !item.ackToken);
	if (missing.length) {
		const id = items.length === 1 ? items[0].backendId : undefined;
		const feed = await getNotificationFeed(id === undefined ? { limit: MAX_NOTIFICATIONS } : { limit: 1, before_id: id + 1 });
		if (notificationScope && notificationScope !== feed.notification_scope) {
			throw new Error('The notification profile changed. Review the current notifications.');
		}
		const byId = new Map(feed.items.filter(item => !item.acknowledged_at && item.status !== 'acknowledged')
			.map(item => [item.id, mapBackendNotification(item)]));
		for (const item of missing) {
			const current = byId.get(item.backendId!);
			if (!current?.ackToken || current.message !== item.message || current.detail !== item.detail || current.type !== item.type) {
				throw new Error('The notification could not be verified. Review the current notifications.');
			}
			tokens[item.backendId!] = current.ackToken;
		}
	}
	for (const item of items) {
		if (item.ackToken) tokens[item.backendId!] = item.ackToken;
	}
	return tokens;
}

function isSameNotice(current: ToastItem, reviewed: ToastItem): boolean {
	return current.id === reviewed.id && current.ackToken === reviewed.ackToken
		&& current.message === reviewed.message && current.detail === reviewed.detail && current.type === reviewed.type;
}

export async function dismissToast(id: string): Promise<void> {
	const target = get(toasts).find((toast) => toast.id === id);
	if (!target) return;
	const backendId = target.backendId;
	if (typeof backendId !== 'number') {
		toasts.update((list) => list.filter((toast) => toast.id !== id));
		return;
	}
	if (get(dismissingNotificationIds).has(backendId)) return;
	const revision = connectionRevision;
	setDismissalPending([backendId], true);
	try {
		const tokens = await reviewTokens([target]);
		if (revision !== connectionRevision || !get(toasts).some(item => isSameNotice(item, target))) return;
		const result = await acknowledgeNotification(backendId, tokens[backendId]);
		if (revision !== connectionRevision) return;
		if (result?.ok !== true || result.item?.id !== backendId || result.item.status !== 'acknowledged') {
			throw new Error('Acknowledgement was not confirmed.');
		}
		removeAcknowledgedNotifications([backendId], tokens);
		toasts.update(list => list.filter(item => !isSameNotice(item, target)));
		triggerHeartbeat();
	} catch (error) {
		if (revision !== connectionRevision) return;
		if (error instanceof ApiError && error.status === 409) void hydrateBackendNotifications();
		throw error;
	} finally {
		if (revision === connectionRevision) setDismissalPending([backendId], false);
	}
}

export async function dismissAll(): Promise<void> {
	const current = get(toasts);
	const pending = get(dismissingNotificationIds);
	const reviewed = current.filter(item => typeof item.backendId === 'number' && !pending.has(item.backendId));
	const backendIds = reviewed.map(item => item.backendId!);
	toasts.update(list => list.filter(item => typeof item.backendId === 'number'));
	if (!backendIds.length) return;

	const revision = connectionRevision;
	setDismissalPending(backendIds, true);
	try {
		const tokens = await reviewTokens(reviewed);
		const latest = get(toasts);
		if (revision !== connectionRevision || !reviewed.every(item => latest.some(current => isSameNotice(current, item)))) return;
		const result = await acknowledgeNotifications(backendIds, tokens);
		if (revision !== connectionRevision) return;
		const verified = new Set(result?.ok === true && Array.isArray(result.items)
			? result.items.filter(item => item?.status === 'acknowledged').map(item => item.id)
			: []);
		const confirmed = backendIds.filter(id => verified.has(id));
		removeAcknowledgedNotifications(confirmed, tokens);
		toasts.update(list => list.filter(item => !verified.has(item.backendId!) || !reviewed.some(target => isSameNotice(item, target))));
		if (confirmed.length) triggerHeartbeat();
		if (confirmed.length !== backendIds.length) throw new Error('Some acknowledgements were not confirmed.');
	} catch (error) {
		if (revision !== connectionRevision) return;
		if (error instanceof ApiError && error.status === 409) void hydrateBackendNotifications();
		throw error;
	} finally {
		if (revision === connectionRevision) setDismissalPending(backendIds, false);
	}
}

function backendSeverityToType(severity: string | undefined, category?: string): ToastType {
	if (category === 'system_recovered' || category === 'test') return 'success';
	const norm = String(severity ?? '').toLowerCase();
	if (norm === 'critical' || norm === 'fail') return 'error';
	if (norm === 'warn') return 'warning';
	return 'info';
}

function mapBackendNotification(item: ForvenNotification): ToastItem {
	const category = typeof item.metadata?.category === 'string' ? item.metadata.category : undefined;
	const parsedTs = item.created_at ? Date.parse(item.created_at) : NaN;
	const createdAt = Number.isFinite(parsedTs) ? parsedTs : Date.now();
	const title = String(item.title ?? '').trim() || 'Forven update';
	const summary = String(item.summary ?? '').trim();
	const severity = String(item.severity ?? 'info').toLowerCase();
	const critical = severity === 'critical';
	return {
		id: `backend-${item.id}-${++toastCounter}`,
		backendId: item.id,
		ackToken: nonemptyString(item.ack_token) ?? undefined,
		fromFeed: true,
		message: title,
		detail: summary && summary !== title ? summary : undefined,
		type: backendSeverityToType(item.severity, category),
		category,
		critical,
		href: (category && BACKEND_CATEGORY_ROUTE[category]) || '/diagnostics',
		duration: critical ? CRITICAL_NOTIFY_MS : DEFAULT_NOTIFY_MS,
		repeat: 1,
		createdAt,
	};
}

let hydrateInFlight: Promise<void> | null = null;
let acknowledgedDuringHydration: Map<number, string> | null = null;

export function invalidateNotificationConnection(): void {
	if (notificationScope) {
		savedNotices = { scope: notificationScope, items: get(toasts).filter(item => item.backendId === undefined) };
	}
	notificationScope = null;
	connectionRevision++;
	hydrateInFlight = null;
	acknowledgedDuringHydration = null;
	dismissingNotificationIds.set(new Set());
	toasts.update(list => list.filter(item => item.backendId === undefined && !item.category && !savedNotices.scope));
}

/** Merge unacknowledged actionable backend notifications into the Notification Center. */
export function hydrateBackendNotifications(): Promise<void> {
	if (typeof window === 'undefined') return Promise.resolve();
	if (!hydrateInFlight) {
		const revision = connectionRevision;
		const initial = get(toasts);
		const ignored = new Map<number, string>();
		acknowledgedDuringHydration = ignored;
		const request = getNotificationFeed({ limit: MAX_NOTIFICATIONS, actionable: true })
			.then((feed) => {
				if (revision !== connectionRevision || !Array.isArray(feed?.items)) return;
				const scope = nonemptyString(feed.notification_scope);
				if (notificationScope && notificationScope !== scope) invalidateNotificationConnection();
				const restored = scope && scope === savedNotices.scope ? savedNotices.items : [];
				savedNotices = { scope, items: [] };
				notificationScope = scope;
				const list = get(toasts);
				const backendItems = new Map(feed.items.filter(item => !item.acknowledged_at && item.status !== 'acknowledged'
					&& !(item.ack_token && ignored.get(item.id) === item.ack_token))
					.map(item => [item.id, mapBackendNotification(item)]));
				for (const item of list) {
					if (item.backendId === undefined) continue;
					if (item.ackToken && ignored.get(item.backendId) === item.ackToken) continue;
					const fetched = backendItems.get(item.backendId);
					if (!fetched && !item.fromFeed) backendItems.set(item.backendId, item);
					else if (fetched && fetched.ackToken === item.ackToken && fetched.message === item.message && fetched.detail === item.detail) {
						backendItems.set(item.backendId, { ...fetched, id: item.id, repeat: item.repeat });
					} else if (fetched && !item.fromFeed && !initial.includes(item)) {
						backendItems.set(item.backendId, item);
					}
				}
				const local = list.filter(item => item.backendId === undefined);
				const currentIds = new Set(local.map(item => item.id));
				const merged = [...local, ...restored.filter(item => !currentIds.has(item.id)), ...backendItems.values()];
				toasts.set(trimToCap(merged.sort((a, b) => b.createdAt - a.createdAt)));
			})
			.catch(() => {
				// Backend unavailable or offline: keep locally persisted items.
			})
			.finally(() => {
				if (hydrateInFlight === request) {
					hydrateInFlight = null;
					acknowledgedDuringHydration = null;
				}
			});
		hydrateInFlight = request;
	}
	return hydrateInFlight;
}
