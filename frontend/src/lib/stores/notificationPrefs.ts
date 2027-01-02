/**
 * Notification preferences: which events pop up, which sidebar badges show,
 * and which events go to Discord. Stored on the backend
 * (GET/PUT /api/notifications/preferences) so every browser and the desktop
 * app agree.
 *
 * The store starts at the catalog defaults and keeps them for any key the
 * backend does not return, so a slow or failed load never silences an alert
 * that is on by default. Locked safety alerts ignore the store entirely.
 */
import { get, writable } from 'svelte/store';
import { getNotificationPreferences, updateNotificationPreferences } from '$lib/api';
import {
	TEST_CATEGORY,
	defaultNotificationPrefs,
	getCategory,
	getNavBadge,
} from '$lib/notifications/catalog';

export type NotificationPrefs = Record<string, unknown>;

export const notificationPrefs = writable<NotificationPrefs>(defaultNotificationPrefs());

/** Pop-up on for this category? Locked safety alerts and tests always are. */
export function popupEnabled(prefs: NotificationPrefs, categoryId: string): boolean {
	if (categoryId === TEST_CATEGORY) return true;
	const category = getCategory(categoryId);
	if (!category?.popup) return false;
	if (category.popup.locked || !category.popup.key) return true;
	const value = prefs[category.popup.key];
	return typeof value === 'boolean' ? value : category.popup.default;
}

/** Is the sidebar badge for this route switched on? */
export function badgeEnabled(prefs: NotificationPrefs, href: string): boolean {
	const badge = getNavBadge(href);
	if (!badge) return false;
	const value = prefs[badge.key];
	return typeof value === 'boolean' ? value : badge.default;
}

let loadPromise: Promise<void> | null = null;
let writes: Promise<void> = Promise.resolve();
let pendingWrites = 0;
let revision = 0;

export function loadNotificationPrefs(): Promise<void> {
	if (!loadPromise) {
		const read = revision;
		loadPromise = getNotificationPreferences()
			.then((stored) => {
				if (read === revision && pendingWrites === 0 && stored && typeof stored === 'object' && !Array.isArray(stored)) {
					notificationPrefs.set({ ...defaultNotificationPrefs(), ...stored });
				}
			})
			.catch(() => {
				// Keep the defaults; the next load (e.g. a later mount) retries.
			})
			.finally(() => {
				loadPromise = null;
			});
	}
	return loadPromise;
}

/**
 * Save some switches. Applied immediately (optimistic) and rolled back if the
 * backend refuses, so the caller can surface the error.
 */
export function setNotificationPrefs(updates: Record<string, boolean>): Promise<void> {
	const submitted = { ...updates };
	revision++;
	pendingWrites++;
	const write = writes.then(async () => {
		const previous = get(notificationPrefs);
		notificationPrefs.update((current) => ({ ...current, ...submitted }));
		try {
			const saved = await updateNotificationPreferences(submitted);
			if (!saved || Object.entries(submitted).some(([key, value]) => saved[key] !== value)) {
				throw new Error('The server did not confirm the notification preferences.');
			}
			notificationPrefs.update((current) => ({ ...current, ...saved }));
		} catch (error) {
			notificationPrefs.update((current) => {
				const next = { ...current };
				for (const key of Object.keys(submitted)) next[key] = previous[key];
				return next;
			});
			throw error;
		}
	}).finally(() => {
		revision++;
		pendingWrites--;
	});
	writes = write.catch(() => {});
	return write;
}

/** Every catalog switch back to its default (Discord transport untouched). */
export function resetNotificationPrefs(): Promise<void> {
	return setNotificationPrefs(defaultNotificationPrefs());
}
