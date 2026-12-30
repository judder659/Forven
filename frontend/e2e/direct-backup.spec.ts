import { expect, test } from 'playwright/test';
import type { StorageStatus } from '../src/lib/api/storage';

const file = 'forven-scheduled-20261222T020106000001Z-abcdef1234567890abcdef1234567890.fva';
const status: StorageStatus = {
	revision: 'fixture',
	archive: {
		directory: '/mnt/fixture/Forven', backups: true, automatic: true,
		remove_local: true, results: true, minimum_days: 90
	},
	backup_route: 'direct',
	database_backup: {
		state: 'error', reason: 'pre-migration',
		started_at: '2026-12-23T02:00:00Z', finished_at: '2026-12-23T02:00:05Z',
		message: 'Reconnect the original drive.', verified_at: '2026-12-22T02:01:09Z',
		file, bytes: 9_717_362_688, stored_bytes: 1_920_000_000
	},
	usage: {
		database_bytes: 9_717_362_688, backup_bytes: 0, results_bytes: 10_000_000,
		free_bytes: 10_300_000_000, required_bytes: 9_717_362_688, scanning: false, error: null
	},
	job: null
};

for (const width of [390, 1440]) {
	test(`Failed direct backup retains the prior recovery point at ${width}px`, async ({ page }) => {
		await page.setViewportSize({ width, height: 880 });
		await page.emulateMedia({ reducedMotion: 'reduce' });
		const unexpected: string[] = [];
		page.on('pageerror', error => unexpected.push(error.message));
		await page.route(url => url.pathname.startsWith('/api/'), async route => {
			const request = route.request();
			const path = new URL(request.url()).pathname;
			if (request.method() === 'GET') {
				if (path === '/api/system/storage') return route.fulfill({ json: status });
				if (!path.startsWith('/api/system/storage/')) return route.continue();
			}
			unexpected.push(`${request.method()} ${path}`);
			return route.abort();
		});
		await page.goto('/settings#data/group-data-archive');
		await page.getByRole('button', { name: 'Close setup guide' }).click({ timeout: 15_000 });
		const group = page.getByTestId('group-data-archive');
		const panel = group.getByRole('region', { name: 'Database backup status' });
		await expect(group.getByText('Direct to archive')).toBeVisible();
		await expect(group.getByText(/Local reserve for the database write log/)).toBeVisible();
		await expect(panel.getByRole('alert')).toContainText('Pre-upgrade backup · Reconnect the original drive.');
		await expect(panel.getByText('Failed', { exact: true })).toBeVisible();
		await expect(panel.getByText(/Last verified/)).toBeVisible();
		await expect(panel.getByText(file)).toBeVisible();
		await expect.poll(() => panel.evaluate(section => {
			for (let el: HTMLElement | null = section; el; el = el.parentElement) {
				if (el.scrollWidth > el.clientWidth + 1) return false;
			}
			return true;
		})).toBe(true);
		expect(unexpected).toEqual([]);
	});
}
