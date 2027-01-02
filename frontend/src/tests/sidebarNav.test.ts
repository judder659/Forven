import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const appStoreMocks = vi.hoisted(() => ({
	page: {
		subscribe(callback: (value: { url: URL }) => void) {
			callback({ url: new URL('http://localhost/data') });
			return () => {};
		},
	},
}));

vi.mock('$app/stores', () => ({
	page: appStoreMocks.page,
}));

vi.mock('$lib/stores/navMetrics', () => ({
	navBadges: {
		subscribe(callback: (value: Record<string, unknown>) => void) {
			callback({});
			return () => {};
		},
	},
	navIndicators: {
		subscribe(callback: (value: Record<string, unknown>) => void) {
			callback({});
			return () => {};
		},
	},
	markNavSeen: vi.fn(),
}));

import Sidebar from '../lib/components/Sidebar.svelte';

type MountedComponent = ReturnType<typeof mount>;

describe('Sidebar navigation', () => {
	let target: HTMLDivElement;
	let app: MountedComponent | null = null;

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
	});

	afterEach(() => {
		if (app) {
			unmount(app);
			app = null;
		}
		target.remove();
		vi.clearAllMocks();
	});

	it('places Strategy Creator right after Data, with no Crucibles entry', () => {
		app = mount(Sidebar, {
			target,
			props: { connectionStatus: 'connected' },
		});

		const links = Array.from(target.querySelectorAll('nav[aria-label="Primary navigation"] a[aria-label]'))
			.map((node) => node.getAttribute('aria-label'));
		const dataIndex = links.indexOf('Data');
		const creatorIndex = links.indexOf('Strategy Creator');

		expect(dataIndex).toBeGreaterThanOrEqual(0);
		expect(creatorIndex).toBe(dataIndex + 1);
		expect(links).not.toContain('Crucibles');
	});

	it('finds secondary pages by task and clears the filter with Escape', async () => {
		app = mount(Sidebar, { target });
		const search = target.querySelector('input[type="search"]') as HTMLInputElement;
		expect(target.querySelector('[aria-current="page"]')?.getAttribute('href')).toBe('/data');
		expect(target.querySelector('a[href="/lab/backtests"]')).toBeTruthy();
		expect(target.querySelector('a[href="/propr"]')).toBeNull();
		search.value = 'code REVIEW';
		search.dispatchEvent(new Event('input'));
		await tick();
		expect(target.querySelector('a[href="/pipeline?tab=code-review"]')).toBeTruthy();
		search.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
		await tick();
		expect(search.value).toBe('');
		expect(target.querySelector('a[href="/pipeline?tab=code-review"]')).toBeNull();
		search.value = 'missions';
		search.dispatchEvent(new Event('input'));
		await tick();
		expect(target.querySelector('a[href="/agents?tab=missions"]')).toBeTruthy();
		search.value = 'Discoveries';
		search.dispatchEvent(new Event('input'));
		await tick();
		expect(target.querySelector('a[href="/agents?tab=discoveries"]')).toBeTruthy();
	});
});
