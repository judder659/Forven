import { defineConfig } from 'playwright/test';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const packaged = process.env.FORVEN_E2E_PACKAGED === '1';
const build = fileURLToPath(new URL('./build/', import.meta.url));

// The e2e backend is a REAL `forven.api` boot — same process CI ships — but:
// - on its own port so it never collides with a dev instance on 8003,
// - with FORVEN_HOME pointed at a throwaway temp dir so it can never read or
//   write a real install's DB/config,
// - control-plane only (no scheduler/agent/brain/daemon loops) so runs are
//   deterministic and network-quiet.
const backendPort = 8017;
const backendOrigin = `http://127.0.0.1:${backendPort}`;
// Exercise FastAPI's actual packaged mount, including direct deep links.
const baseURL = packaged ? backendOrigin : 'http://127.0.0.1:4173';
const e2eHome = mkdtempSync(join(tmpdir(), 'forven-e2e-home-'));

export default defineConfig({
	testDir: './e2e',
	fullyParallel: false,
	retries: process.env.CI ? 1 : 0,
	timeout: 30_000,
	use: {
		baseURL,
		trace: 'on-first-retry',
	},
	projects: [
		{
			name: 'chromium',
			use: {
				browserName: 'chromium',
			},
		},
	],
	webServer: [
		{
			command: 'python -m forven.api',
			cwd: '..',
			url: `${backendOrigin}/health`,
			reuseExistingServer: false,
			timeout: 180_000,
			env: {
				FORVEN_PORT: String(backendPort),
				FORVEN_FRONTEND_DIR: packaged ? build : '',
				FORVEN_CORS_ORIGINS: baseURL,
				FORVEN_HOME: e2eHome,
				FORVEN_API_CONTROL_PLANE_ONLY: '1',
			},
		},
		...(packaged ? [] : [{
			command: 'npm run dev -- --host 127.0.0.1 --port 4173 --strictPort',
			url: `${baseURL}/`,
			reuseExistingServer: !process.env.CI,
			timeout: 120_000,
			env: {
				FORVEN_API_ORIGIN: backendOrigin,
				FORVEN_CLIENT_BASE: backendOrigin,
			},
		}]),
	],
});
