import { writable } from 'svelte/store';
import { getSettings } from '$lib/api';

// The setup dialog and the Settings page can mount together. Share only the
// current request. Never cache credentials or serve a pre-save read after a write.
type SettingsRead = ReturnType<typeof getSettings>;
let pending: SettingsRead | null = null;
export const settingsRevision = writable(0);

export function readSettings(): SettingsRead {
	if (!pending) {
		const request = getSettings().finally(() => {
			if (pending === request) pending = null;
		});
		pending = request;
	}
	return pending;
}

export function refreshSettings(): void {
	pending = null;
	settingsRevision.update((revision) => revision + 1);
}
