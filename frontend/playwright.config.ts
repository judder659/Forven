import { defineConfig } from 'playwright/test';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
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
// Workers reload this config. Share only the runner's disposable API profile
// with the single-step comparison fixture, never a caller-supplied home.
if (process.env.TEST_WORKER_INDEX === undefined) process.env.FORVEN_E2E_MISSION_HOME = e2eHome;
const protectedHome = join(e2eHome, 'protected');
const protectedOrigin = 'http://127.0.0.1:8018';
// Independent disposable credentials per process tree. Never read real operator keys.
const testKey = process.env.FORVEN_E2E_TEST_KEY ??= randomBytes(24).toString('base64url');
const testOperator = process.env.FORVEN_E2E_TEST_OPERATOR ??= randomBytes(24).toString('base64url');
// Only remove the unique directory created by this process, after the test
// web servers have stopped. Never take a cleanup path from the environment.
process.once('exit', () => rmSync(e2eHome, { recursive: true, force: true, maxRetries: 3 }));

export default defineConfig({
	testDir: './e2e',
	fullyParallel: false,
	retries: 0,
	timeout: 30_000,
	use: {
		baseURL,
		trace: 'retain-on-failure',
	},
	projects: [
		{
			name: 'chromium',
			use: {
				browserName: 'chromium',
			},
		},
		{
			// This journey completes setup and installs candles. Run after
			// the untouched-profile checks so their starting state is stable.
			name: 'first-run',
			testDir: './journeys',
			dependencies: ['chromium'],
			workers: 1,
			use: { browserName: 'chromium' },
		},
		...(packaged ? [{
			name: 'protected',
			testDir: './guarded',
			use: { browserName: 'chromium' as const, baseURL: protectedOrigin, trace: 'off' as const },
		}] : []),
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
				HOME: e2eHome,
				USERPROFILE: e2eHome,
				FORVEN_BIND_HOST: '127.0.0.1',
				FORVEN_AUTH_REQUIRED: '0',
				FORVEN_API_KEY: '',
				FORVEN_OPERATOR_KEY: '',
				// Exercise the real defaults, even from an operator shell.
				FORVEN_EXECUTION_MODE: '',
				FORVEN_ENV: '',
				FORVEN_PROPR_ENABLED: '0',
				// The directed paper comparison is opt-in only on this disposable profile.
				FORVEN_RESEARCH_MISSIONS: '1',
				FORVEN_RESEARCH_PHASE2: '1',
				FORVEN_RESEARCH_PHASE3: '1',
				GIT_ALLOW_PROTOCOL: 'file',
				FORVEN_DATA_DIR: join(e2eHome, 'data', 'ohlcv'),
				FORVEN_REPO_RESULTS_DIR: join(e2eHome, 'results'),
				FORVEN_DEFAULT_SEED_DATA: '',
				FORVEN_ALLOW_MAINNET: '0',
				FORVEN_ALLOW_PROPR_LIVE: '0',
				FORVEN_API_CONTROL_PLANE_ONLY: '1',
			},
		},
		...(packaged ? [{
			command: 'python -m forven.api',
			cwd: '..',
			url: `${protectedOrigin}/health`,
			reuseExistingServer: false,
			timeout: 180_000,
			env: {
				FORVEN_PORT: '8018', FORVEN_FRONTEND_DIR: build,
				FORVEN_CORS_ORIGINS: protectedOrigin, FORVEN_BIND_HOST: '127.0.0.1',
				HOME: protectedHome, USERPROFILE: protectedHome, FORVEN_HOME: protectedHome,
				FORVEN_DATA_DIR: join(protectedHome, 'data', 'ohlcv'),
				FORVEN_REPO_RESULTS_DIR: join(protectedHome, 'results'),
				FORVEN_API_CONTROL_PLANE_ONLY: '1', FORVEN_DEFAULT_SEED_DATA: '',
				FORVEN_EXECUTION_MODE: 'paper', FORVEN_ALLOW_MAINNET: '0', GIT_ALLOW_PROTOCOL: 'file',
				FORVEN_AUTH_REQUIRED: '1', FORVEN_API_KEY: testKey, FORVEN_OPERATOR_KEY: testOperator,
			},
		}] : [{
			command: 'npm run dev -- --host 127.0.0.1 --port 4173 --strictPort',
			url: `${baseURL}/`,
			reuseExistingServer: false,
			timeout: 120_000,
			env: {
				FORVEN_API_ORIGIN: backendOrigin,
				FORVEN_CLIENT_BASE: backendOrigin,
			},
		}]),
	],
});
