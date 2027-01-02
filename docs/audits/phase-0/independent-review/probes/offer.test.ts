import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import ProbationPanel from '$lib/components/probation/ProbationPanel.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async (original) => ({
	...(await original<typeof import('$lib/api/core')>()),
	fetchApi: request,
}));

afterEach(() => {
	cleanup();
	request.mockReset();
});

const eligible = {
	strategy_id: 'S1', stage: 'paper', shared_pool_active: true, in_probation: false,
	record: null, skips: [], ladder: { start_size_pct: 25, step_size_pct: 50, graduate_trades: 15 },
	automation: { auto_entry: false, auto_demote: false, auto_graduate: false },
	entry: {
		strategy_id: 'S1', version: 'review-A', eligible: true, failing: [], notes: [],
		confirmation: { matched: 5 }, need_trades: 3, need_days: 7, paper_days: 10,
		checks: [{ key: 'robustness', ok: true, passed_tests: ['walk_forward'] }],
	},
};

const fit = {
	strategy_id: 'S1', asset: 'BTC', side: 'long', fit: 'trial_fits',
	account_scope: 'scope-A', terms: 'terms-A', strategy_version: 'version-A',
	recommended_tier_pct: 25, sizing_basis_usd: 600, equity_usd: 3000,
	normal_stress_risk_usd: 10, normal_notional_usd: 60,
};

it('keeps start unavailable when the offer belongs to a different strategy', async () => {
	request.mockResolvedValueOnce(eligible).mockResolvedValueOnce({ ...fit, strategy_id: 'S2' });
	const panel = render(ProbationPanel, { props: { strategyId: 'S1' } });
	await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
	expect((panel.getByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
});

it('includes the displayed offer binding when confirming the first live tier', async () => {
	request.mockResolvedValueOnce(eligible).mockResolvedValueOnce(fit).mockResolvedValueOnce(eligible);
	const panel = render(ProbationPanel, { props: { strategyId: 'S1' } });
	const button = await panel.findByTestId('probation-start');
	await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
	await fireEvent.click(button);
	expect(panel.getByRole('dialog').textContent).toContain('25% of normal size');
	await fireEvent.input(panel.getByTestId('typed-confirm-phrase'), { target: { value: 'PROBATION' } });
	await fireEvent.click(panel.getByTestId('typed-confirm-submit'));
	await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
	const [path, config] = request.mock.calls[2];
	expect(path).toBe('/probation/strategies/S1/start');
	expect(JSON.parse(config.body).confirm).toBe('PROBATION');
	// A server-issued equivalent to this terms digest could also bind the reviewed offer.
	expect(config.body).toContain(fit.terms);
});
