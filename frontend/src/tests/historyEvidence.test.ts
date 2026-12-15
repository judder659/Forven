import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import History from '../routes/lab/backtests/+page.svelte';

vi.mock('$lib/api', () => ({
	getResultsPage: async () => ({
		current_engine_version: 11, offset: 0, total: 3, symbols: [], types: [], remote_capped: false,
		items: [
			{ id: 'old', engine_version: 10, total_return: -1, verdict: 'Strong' },
			{ id: 'new', engine_version: 11, total_return: 0, verdict: 'Strong' },
			{ id: 'unstamped', total_return: null }
		]
	})
}));

afterEach(() => { cleanup(); sessionStorage.clear(); });

it('explains which backtest needs a rerun and keeps missing returns distinct from zero', async () => {
	render(History);
	const previous = (await screen.findByText('old')).closest('tr');
	expect(previous).toHaveTextContent('Engine 10 · Rerun on engine 11');
	expect(previous).toHaveTextContent('Historical · Strong');
	expect(previous).toHaveTextContent('-1.00%');
	const current = screen.getByText('new').closest('tr');
	expect(current).toHaveTextContent('Engine 11');
	expect(current).toHaveTextContent('0.00%');
	expect(current).not.toHaveTextContent('Historical');
	const legacy = screen.getByText('unstamped').closest('tr');
	expect(legacy).toHaveTextContent('Engine unrecorded');
	expect(legacy).not.toHaveTextContent('0.00%');
});
