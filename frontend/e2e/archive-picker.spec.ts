import { expect, test } from 'playwright/test';

// A local GVfs mount name can contain a literal %20. The native picker has
// already decoded any file URI, so preserve both that suffix and real spaces.
const selected = '/run/user/1000/gvfs/smb-share:server=example.test,share=backup%20drive/Forven files';
const browseEndpoint = '/api/system/storage/archive/browse';

for (const viewport of [{ width: 1440, height: 960 }, { width: 390, height: 844 }]) {
	test(`Archive Browse preserves a cancelled draft and only selects a folder at ${viewport.width}px`, async ({ page }) => {
		await page.setViewportSize(viewport);
		await page.emulateMedia({ reducedMotion: 'reduce' });
		const problems: string[] = [];
		const requests: string[] = [];
		let cancel!: () => void;
		const picker = new Promise<void>(resolve => { cancel = resolve; });
		page.on('pageerror', error => problems.push(error.message));
		page.on('console', message => { if (message.type() === 'error') problems.push(message.text()); });

		// Read the actual isolated settings and storage status. Never open a
		// native window, test a filesystem path, or persist settings in CI.
		await page.route(url => url.pathname.startsWith('/api/'), async route => {
			const request = route.request();
			const { pathname, search } = new URL(request.url());
			if (request.method() === 'POST' && pathname === browseEndpoint && !search) {
				const first = requests.push(request.postData() ?? '') === 1;
				if (first) await picker;
				return route.fulfill({ json: { directory: first ? null : selected } });
			}
			if (request.method() === 'GET' && pathname !== browseEndpoint) return route.continue();
			problems.push(`${request.method()} ${pathname}`);
			await route.abort();
		});

		const group = page.getByTestId('group-data-archive');
		const folder = group.getByLabel('Archive folder', { exact: true });
		const browse = group.getByRole('button', { name: 'Browse…' });
		const testFolder = group.getByRole('button', { name: 'Test folder' });
		const fits = () => expect.poll(() => group.evaluate(section => {
			for (let el: HTMLElement | null = section; el; el = el.parentElement) {
				if (el.scrollWidth > el.clientWidth + 1) return false;
			}
			return true;
		})).toBe(true);

		try {
			await page.goto('/settings#data/group-data-archive');
			await page.getByRole('button', { name: 'Close setup guide' }).click({ timeout: 15_000 });
			await expect(group.getByRole('heading', { name: 'Storage & archives' })).toBeVisible();
			await expect(folder).toHaveValue('');
			await expect(testFolder).toBeDisabled();
			expect(requests).toEqual([]);

			const draft = '/mnt/Backup drive/Manual draft';
			await folder.fill(draft);
			await folder.press('Tab');
			await expect(browse).toBeFocused();
			await expect(browse).toBeInViewport({ ratio: 1 });
			await page.keyboard.press('Enter');
			await expect(group.getByText(/cancel in the folder picker/i)).toBeVisible();
			await expect(folder).toBeDisabled();
			await expect(testFolder).toBeDisabled();
			await fits();
			cancel();
			await expect(browse).toBeEnabled();
			await expect(folder).toHaveValue(draft);
			await expect(testFolder).toBeEnabled();

			await folder.press('Tab');
			await expect(browse).toBeFocused();
			await page.keyboard.press('Space');
			await expect(folder).toHaveValue(selected);
			await expect(testFolder).toBeEnabled();
			await expect(group.getByRole('button', { name: 'Connect archive' })).toBeDisabled();
			await expect(group.getByLabel('New recovery passphrase')).toHaveCount(0);
			await fits();

			await page.evaluate(() => { window.location.hash = '#system'; });
			await page.getByRole('button', { name: 'Stay on page' }).click();
			await expect(page).toHaveURL(/\/settings#data\/group-data-archive$/);
			await expect(folder).toHaveValue(selected);
			await group.getByRole('button', { name: 'Discard archive edits' }).click();
			await expect(folder).toHaveValue('');
			expect(requests).toEqual(['{}', '{}']);
			expect(problems).toEqual([]);
		} finally {
			cancel();
			await page.unrouteAll({ behavior: 'wait' });
		}
	});
}
