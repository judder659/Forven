import { expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const getResultsPage = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ getResultsPage }));

import BacktestHistory from '../routes/lab/backtests/+page.svelte';

it('links completed backtests to their reports and other artifacts to their strategy', async () => {
	const base = { strategy_id: 'S0001', symbol: 'BTC', created_at: '2026-03-01T00:00:00Z' };
	getResultsPage.mockResolvedValue({
		items: [
			{ ...base, id: 'R0001', result_type: 'backtest', strategy_name: 'Backtest strategy' },
			{ ...base, id: 'O0001', result_type: 'optimization', strategy_name: 'Optimized strategy' },
		],
		total: 2, offset: 0, symbols: ['BTC'], types: ['backtest', 'optimization'],
	});
	const target = document.createElement('div');
	document.body.appendChild(target);
	const app = mount(BacktestHistory, { target });
	try {
		await vi.waitFor(() => expect(target.querySelectorAll('tbody tr')).toHaveLength(2));
		const links = target.querySelectorAll('tbody a');
		expect(links[0].getAttribute('href')).toBe('/lab/strategy/S0001?returnTo=%2Flab%2Fbacktests&resultId=R0001');
		expect(links[1].getAttribute('href')).toBe('/lab/strategy/S0001?returnTo=%2Flab%2Fbacktests');
		target.querySelector<HTMLButtonElement>('button[aria-label="Run details for O0001"]')!.click();
		await tick();
		expect(target.querySelector('tr.detail a')?.textContent).toContain('Open strategy');
	} finally {
		await unmount(app);
		target.remove();
		sessionStorage.removeItem('forven.backtests.view');
	}
});
