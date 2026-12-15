import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import VitalsPanel from '$lib/components/strategy/VitalsPanel.svelte';

afterEach(cleanup);

describe('Session preview confidence', () => {
	const stats = {
		long_trades: 5, short_trades: 0, net_return: 0, win_rate: 0.2, profit_factor: 1,
		profit_factor_is_infinite: false, max_drawdown: 0.1, avg_trade: 0, avg_bars_held: 4, exposure: 0,
		fees: 0, funding: 0, start: null, end: null, bars: 50, trades: 5,
	};

	it.each([0, 0.965])('shows score %s without implying promotion eligibility', probability => {
		const view = render(VitalsPanel, { props: { vitals: {
			in_sample: stats, out_of_sample: stats, all: stats, traps: [], deflated_sharpe: { probability, trials: 11 },
		} } });
		const display = view.getByTestId('deflated-sharpe').textContent;
		expect(display).toContain(String(probability));
		expect(display).toContain('11 trials this session');
		expect(display).toContain('Gauntlet evaluates promotion separately');
		expect(display).not.toMatch(/chance|passed|%/);
	});

	it.each([[4, 'at least 5'], [5, 'Check the variation']] as const)('distinguishes missing data after %i trades', (trades, reason) => {
		const view = render(VitalsPanel, { props: { vitals: {
			in_sample: stats, out_of_sample: { ...stats, trades }, all: stats, traps: [], deflated_sharpe: null,
		} } });
		expect(view.getByTestId('deflated-sharpe').textContent).toContain(reason);
	});
});
