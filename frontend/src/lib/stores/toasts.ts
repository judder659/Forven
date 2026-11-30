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

function loadStoredItems(): ToastItem[] {
	if (typeof window === 'undefined') return [];
	try {
		const raw = window.localStorage.getItem(NOTIFICATION_STORAGE_ID);
		if (!raw) return [];
		const parsed = JSON.parse(raw);
		if (!Array.isArray(parsed)) return [];
		return parsed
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
			.slice(0, MAX_NOTIFICATIONS);
	} catch {
		return [];
	}
}

function saveStoredItems(items: ToastItem[]): void {
	if (typeof window === 'undefined') return;
	try {
		if (items.length === 0) window.localStorage.removeItem(NOTIFICATION_STORAGE_ID);
		else window.localStorage.setItem(NOTIFICATION_STORAGE_ID, JSON.stringify(items.slice(0, MAX_NOTIFICATIONS)));
	} catch {
		// Storage full or blocked: notifications still hold for this session.
	}
}

export const toasts = writable<ToastItem[]>(loadStoredItems());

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

	const current = get(toasts);

	// Deduplicate by backendId if this backend notification is already present.
	if (typeof input.backendId === 'number') {
		const byBackend = current.find((toast) => toast.backendId === input.backendId);
		if (byBackend) return byBackend.id;
	}

	// Fold an identical undismissed notification into a single row and bubble it to the top.
	const existing = current.find(
		(toast) => toast.category === input.category && toast.message === input.message && toast.detail === input.detail,
	);
	if (existing) {
		const updated: ToastItem = {
			...existing,
			repeat: existing.repeat + 1,
			createdAt: Date.now(),
			backendId: input.backendId ?? existing.backendId,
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
	});
}

export function dismissToast(id: string): void {
	const target = get(toasts).find((toast) => toast.id === id);
	toasts.update((list) => list.filter((toast) => toast.id !== id));
	if (typeof target?.backendId === 'number') {
		void acknowledgeNotification(target.backendId)
			.then(() => triggerHeartbeat())
			.catch(() => {
				// Best-effort sync; Diagnostics inbox remains authoritative.
			});
	}
}

export function dismissAll(): void {
	const current = get(toasts);
	const backendIds = current
		.map((toast) => toast.backendId)
		.filter((id): id is number => typeof id === 'number');
	toasts.set([]);
	if (backendIds.length > 0) {
		void acknowledgeNotifications(backendIds)
			.then(() => triggerHeartbeat())
			.catch(() => {
				// Best-effort sync; Diagnostics inbox remains authoritative.
			});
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
		id: `backend-${item.id}`,
		backendId: item.id,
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

/** Merge unacknowledged actionable backend notifications into the Notification Center. */
export function hydrateBackendNotifications(): Promise<void> {
	if (typeof window === 'undefined') return Promise.resolve();
	if (!hydrateInFlight) {
		hydrateInFlight = getNotificationFeed({ limit: 50, actionable: true })
			.then((feed) => {
				const backendItems = (feed.items ?? []).filter((item) => !item.acknowledged_at);
				if (backendItems.length === 0) return;
				toasts.update((list) => {
					const existingBackendIds = new Set(
						list.map((t) => t.backendId).filter((id): id is number => typeof id === 'number'),
					);
					const additions = backendItems
						.filter((item) => !existingBackendIds.has(item.id))
						.map(mapBackendNotification);
					if (additions.length === 0) return list;
					const merged = [...list, ...additions].sort((a, b) => b.createdAt - a.createdAt);
					return trimToCap(merged);
				});
			})
			.catch(() => {
				// Backend unavailable or offline: keep locally persisted items.
			})
			.finally(() => {
				hydrateInFlight = null;
			});
	}
	return hydrateInFlight;
}
