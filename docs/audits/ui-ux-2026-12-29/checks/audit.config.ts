import { defineConfig } from 'playwright/test';
import { resolve } from 'node:path';

const out = process.env.UX_RESULTS;
const baseURL = process.env.FORVEN_CORS_ORIGINS;
const api = process.env.FORVEN_API_ORIGIN;
if (!out || !baseURL || !api || !process.env.UX_WEB_PORT) throw Error('Run reproduce.py from this audit.');

export default defineConfig({
	testDir: '.', workers: 1, retries: 0, timeout: 60_000, reporter: 'list',
	outputDir: resolve(out, 'playwright'),
	expect: { timeout: 15_000 },
	use: {
		baseURL, browserName: 'chromium', viewport: { width: 1366, height: 768 },
		launchOptions: { executablePath: process.env.UX_BROWSER || undefined },
		screenshot: 'only-on-failure', actionTimeout: 15_000, serviceWorkers: 'block',
	},
	webServer: [
		{ command: 'python -m forven.api', cwd: '../..', url: api + '/health', timeout: 150_000, reuseExistingServer: false },
		{ command: 'node node_modules/vite/bin/vite.js dev --host 127.0.0.1 --strictPort --port ' + process.env.UX_WEB_PORT,
			cwd: '..', url: baseURL, timeout: 120_000, reuseExistingServer: false },
	],
});
