/** Return only a local router path. A nested query may contain encoded filters. */
export function localReturnPath(value: string | null, page: URL, fallback = '/lab'): string {
	if (!value || value.trim() !== value || value.startsWith('//') || /[\\\u0000-\u001f\u007f]/.test(value)) return fallback;
	try {
		const url = new URL(value, page);
		if ((!value.startsWith('/') && !/^https?:\/\//i.test(value))
			|| url.origin !== page.origin || url.username || url.password
			|| url.pathname.startsWith('//') || /^\/(?:api|ws|_app)(?:\/|$)/i.test(url.pathname)
			|| /%(?:25)*(?:2f|5c|0[0-9a-f]|1[0-9a-f]|7f)/i.test(url.pathname)) return fallback;
		return url.pathname + url.search + url.hash;
	} catch {
		return fallback;
	}
}

/** Task display IDs are stable aliases of the row ID (db.assign_task_display_id). */
export function taskDisplayId(id: number | string): string {
	return `T${String(id).padStart(5, '0')}`;
}

export function taskHref(task: { id: number | string; display_id?: string | null }, from: string): string {
	const id = task.display_id || taskDisplayId(task.id);
	return `/tasks/${encodeURIComponent(id)}?returnTo=${encodeURIComponent(from)}`;
}

export function recallTarget(kind: string, id: string): string | null {
	if (!/^[1-9][0-9]{0,15}$/.test(id) || !Number.isSafeInteger(Number(id))) return null;
	if (kind === 'decisions') return `/brain?tab=decisions&d_id=${id}`;
	if (kind === 'tasks') return taskHref({ id }, '/brain');
	return null;
}
