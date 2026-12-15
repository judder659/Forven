/** The newest selection owns both its pending read and the next poll. */
export function watchReplay<T extends { id: string }>(
	read: (id: string, signal: AbortSignal) => Promise<T>,
	update: (item: T) => boolean,
	failed: (error: string) => void,
) {
	let controller: AbortController | null = null;
	let timer: ReturnType<typeof setTimeout> | null = null;
	function stop() {
		controller?.abort();
		if (timer) clearTimeout(timer);
		timer = null;
	}

	async function open(id: string) {
		stop();
		const active = new AbortController();
		controller = active;
		try {
			const item = await read(id, active.signal);
			if (active.signal.aborted) return;
			if (item.id !== id) throw new Error('The requested replay could not be verified. Refresh the list.');
			if (update(item) && !active.signal.aborted) {
				timer = setTimeout(() => void open(id), 2000);
			}
		} catch (e) {
			if (!active.signal.aborted) failed(e instanceof Error ? e.message : 'Could not read the replay.');
		}
	}
	return { open, stop };
}
