import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vitest/config';
import { lanGuard } from './lan-guard';

const backendOrigin =
	process.env.FORVEN_CLIENT_BASE ||
	process.env.FORVEN_API_ORIGIN ||
	`http://127.0.0.1:${process.env.FORVEN_PORT ?? '8003'}`;
const isVitest = process.env.VITEST === 'true';

export default defineConfig({
	plugins: [sveltekit(), lanGuard()],
	// Each concurrent Playwright dev server owns its dependency cache.
	cacheDir: process.env.FORVEN_E2E_PAPER === '1' ? 'node_modules/.vite-paper' : undefined,
	// Browser credentials must never reach the build or Vite's dev client.
	envPrefix: 'VITE_API_BASE',
	// Prepare lazy UI dependencies together before serving a page. Discovering
	// charts or markdown dependencies later replaces chunks an open tab still needs.
	optimizeDeps: {
		include: ['marked', 'lightweight-charts', 'dompurify', 'svelte-dnd-action']
	},
	resolve: isVitest
		? {
			conditions: ['browser']
		}
		: undefined,
	build: {
		rollupOptions: {
			output: {
				manualChunks(id) {
					if (id.includes('node_modules/lightweight-charts')) return 'vendor-lightweight-charts';
				}
			}
		}
	},
	server: {
		warmup: {
			clientFiles: [
				'./src/routes/+layout.svelte', './src/routes/+page.svelte',
				'./src/routes/live-trades/+page.svelte', './src/routes/paper-trades/+page.svelte',
				'./src/lib/components/trading/desk/TradingDesk.svelte',
			],
		},
		proxy: {
			'/api': {
				target: backendOrigin,
				changeOrigin: true,
				ws: true
			},
			'/health': {
				target: backendOrigin,
				changeOrigin: true
			}
		}
	},
	test: {
		include: ['src/**/*.{test,spec}.{js,ts}'],
		environment: 'jsdom',
		globals: true,
		setupFiles: ['./src/tests/setup.ts'],
		coverage: {
			reporter: ['text', 'json', 'html'],
			exclude: [
				'node_modules/',
				'src/tests/',
				'**/*.d.ts',
				'**/*.config.*',
				'.svelte-kit/'
			]
		}
	}
});
