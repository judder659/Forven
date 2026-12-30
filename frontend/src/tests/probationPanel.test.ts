import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import { graduateProbation, startProbation } from '$lib/api/probation';
import ProbationPanel from '$lib/components/probation/ProbationPanel.svelte';

const request = vi.hoisted(() => vi.fn());
// Keep observation reads separate from the exact request count for reviewed actions.
vi.mock('$lib/api/portfolio', async (original) => ({
	...(await original<typeof import('$lib/api/portfolio')>()),
	getPortfolio: async () => null,
	getDecisions: async () => ({ items: [], total: 0, counts: {} })
}));
vi.mock('$lib/api/core', async (original) => ({ ...(await original<typeof import('$lib/api/core')>()), fetchApi: request }));

const clear = { key: 'live_result', label: 'Live result', ok: true, detail: 'Measured' };
const robust = {
	key: 'robustness', label: 'Robustness tests', ok: true, detail: 'Walk-forward passed',
	passed_tests: ['cost_stress', 'param_jitter', 'monte_carlo', 'walk_forward'],
};
const rejected = { key: 'deflated_sharpe', label: 'Deflated Sharpe', ok: false, detail: 'Below the required confidence', bypassable: true };
const report = { eligible: true, checks: [clear], failing: [] };
const base = {
	strategy_id: 'S1', record: null, skips: [], automation: { auto_entry: false, auto_graduate: false, auto_demote: false },
	ladder: { start_size_pct: 20, step_size_pct: 45, graduate_trades: 15 },
};
const paper = {
	...base, stage: 'paper', in_probation: false,
	entry: { ...report, strategy_id: 'S1', checks: [clear, robust], need_trades: 4, confirmation: { matched: 4 }, notes: [] },
};
const offer = {
	strategy_id: 'S1', asset: 'BTC', side: 'long', fit: 'trial_fits', recommended_tier_pct: 75,
	account_scope: 'wallet-A', strategy_version: 'strategy-A', policy_version: 'policy-A', terms: 'offer-A',
	normal_notional_usd: 20, sizing_basis_usd: 200, equity_usd: 1000, normal_stress_risk_usd: 3,
};
const poolPaper = {
	...paper, shared_pool_active: true,
	entry: { ...paper.entry, version: 'paper-A', trial_offer: offer },
};
const active = {
	...base, stage: 'live_graduated', in_probation: true, max_size_pct: 45, ladder_size_pct: 45,
	record: { strategy_id: 'S1', state: 'active', size_pct: 20, size_locked: true, history: [], bypassed: [] },
	live: { live_trades: 15, live_return_pct: 5, triggers: [] }, graduation: report,
};

const renderPanel = (response: unknown) => {
	request.mockResolvedValueOnce(response);
	return render(ProbationPanel, { props: { strategyId: 'S1' } });
};

describe('Probation safety and status', () => {
	beforeEach(() => request.mockReset());
	afterEach(() => cleanup());

	it('sends both displayed revisions for a pool start and drops the phrase on a refusal', async () => {
		const screen = renderPanel(poolPaper);
		request.mockResolvedValueOnce(offer);
		const button = await screen.findByTestId('probation-start') as HTMLButtonElement;
		await waitFor(() => expect(button.disabled).toBe(false));
		await fireEvent.click(button);
		expect(screen.getByRole('dialog').textContent).toContain('75% of normal size');
		expect(screen.getByRole('dialog').textContent).toContain('wallet-A');
		await fireEvent.input(screen.getByTestId('typed-confirm-phrase'), { target: { value: 'PROBATION' } });
		const revised = { ...offer, terms: 'offer-B', recommended_tier_pct: 25 };
		request.mockRejectedValueOnce(new ApiError(409, 'Refresh the offer'))
			.mockResolvedValueOnce({ ...poolPaper, entry: { ...poolPaper.entry, version: 'paper-B', trial_offer: revised } })
			.mockResolvedValueOnce(revised);
		await fireEvent.click(screen.getByTestId('typed-confirm-submit'));
		await screen.findByText(/25% of normal size/);
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(request).toHaveBeenCalledTimes(5);
		expect(request.mock.calls[2][0]).toBe('/probation/strategies/S1/start');
		expect(JSON.parse(request.mock.calls[2][1].body)).toEqual({
			confirm: 'PROBATION', terms: 'offer-A', evidence_version: 'paper-A',
		});
		await fireEvent.click(screen.getByTestId('probation-start'));
		expect((screen.getByTestId('typed-confirm-phrase') as HTMLInputElement).value).toBe('');
	});

	it.each([
		{ ...offer, strategy_id: 'S2' }, { ...offer, terms: '' }, { ...offer, terms: 'changed' },
		{ ...offer, recommended_tier_pct: null }, { ...offer, recommended_tier_pct: 100 },
		{ ...offer, fit: 'normal_only', recommended_tier_pct: 100 },
	])('holds a different, incomplete or unauthorized offer %#', async fit => {
		const screen = renderPanel(poolPaper);
		request.mockResolvedValueOnce(fit);
		await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
		expect((await screen.findByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
		expect(screen.queryByRole('dialog')).toBeNull();
	});

	it('requires a fresh full check after the explicit lot lookup clears a cold cache', async () => {
		const cold = { key: 'pool_fit', ok: null, code: 'market_lot_unavailable' };
		const screen = renderPanel({ ...poolPaper,
			entry: { ...poolPaper.entry, eligible: false, version: null, trial_offer: null, failing: [cold] } });
		request.mockResolvedValueOnce(offer).mockResolvedValueOnce(poolPaper);
		await waitFor(() => expect((screen.getByTestId('probation-start') as HTMLButtonElement).disabled).toBe(false));
		expect(request.mock.calls.map(([path]) => path)).toEqual([
			'/probation/strategies/S1', '/probation/strategies/S1/trial-fit', '/probation/strategies/S1',
		]);
	});

	it('binds a normal-size exception separately and clears the phrase after a changed offer', async () => {
		const normal = { ...offer, fit: 'normal_only', recommended_tier_pct: 100 };
		const review = (fit: typeof normal) => ({
			...poolPaper, entry: { ...poolPaper.entry, eligible: false, version: null, trial_offer: fit },
		});
		const screen = renderPanel(review(normal));
		request.mockResolvedValueOnce(normal);
		const phrase = await screen.findByLabelText(/Type NORMAL SIZE/);
		await fireEvent.input(phrase, { target: { value: 'NORMAL SIZE' } });
		const changed = { ...normal, terms: 'offer-B', account_scope: 'wallet-B' };
		request.mockRejectedValueOnce(new ApiError(409, 'Refresh the offer'))
			.mockResolvedValueOnce(review(changed)).mockResolvedValueOnce(changed);
		await fireEvent.click(screen.getByRole('button', { name: /Authorize one normal-size cycle/ }));
		await screen.findByText(/Account wallet-B/);
		expect(request.mock.calls[2][0]).toBe('/probation/strategies/S1/normal-size-exception');
		expect(JSON.parse(request.mock.calls[2][1].body)).toEqual({
			confirm: 'NORMAL SIZE', terms: 'offer-A', account_scope: 'wallet-A', strategy_version: 'strategy-A',
			max_loss_usd: 3, ttl_hours: 72,
		});
		expect((screen.getByLabelText(/Type NORMAL SIZE/) as HTMLInputElement).value).toBe('');
		expect((screen.getByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
	});

	it('never silently fetches and accepts a new offer after a batch confirmation', async () => {
		request.mockResolvedValueOnce(poolPaper);
		await expect(startProbation('S1', { confirm: 'PROBATION' })).rejects.toThrow('trial offer');
		expect(request).toHaveBeenCalledExactlyOnceWith('/probation/strategies/S1');
	});

	it('reviews pool costs without showing the retired size ladder', async () => {
		const pool = { ...active, shared_pool_active: true, in_probation: false,
			live: { ...active.live, cost_reviews_pending: 1, evidence_version: 'pool-review' } };
		const screen = renderPanel(pool);
		const panel = await screen.findByTestId('shared-pool-live-panel');
		expect(panel.textContent).not.toMatch(/probation|automatic size increases|20%|graduation/i);
		expect(screen.queryByRole('button', { name: 'Change size' })).toBeNull();
		request.mockResolvedValueOnce({ ...pool, cost_review: { verified: 0, held: ['missing_fills'] } });
		await fireEvent.click(screen.getByRole('button', { name: 'Check netted costs (1)' }));
		await screen.findByText(/missing_fills/);
		expect(request.mock.calls[1][0]).toBe('/probation/strategies/S1/reconcile-costs');
		expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ evidence_version: 'pool-review' });
	});

	it('requests only an explicit history check for the displayed evidence', async () => {
		const live = { ...active.live, cost_reviews_pending: 2, unresolved_trades: 2, closed_trades: 17,
			evidence_version: 'seen', prior_live_trades: 4, probation_net_usd: -10, probation_return_pct: 1 };
		const screen = renderPanel({ ...active, live });
		const button = await screen.findByRole('button', { name: 'Check netted costs (2)' });
		expect(screen.container.textContent).toContain('4 earlier trades');
		expect(screen.container.textContent).toContain('-10 USD net');
		expect(request).toHaveBeenCalledOnce();
		request.mockResolvedValueOnce({ ...active, cost_review: { verified: 1, held: ['missing_fills'] } });
		await fireEvent.click(button);
		await screen.findByText(/Verified costs for 1 trade/);
		expect(screen.container.textContent).toContain('1 still need');
		expect(request).toHaveBeenCalledTimes(2);
		expect(request.mock.calls[1][0]).toBe('/probation/strategies/S1/reconcile-costs');
		expect(request.mock.calls[1][1].timeoutMs).toBe(120_000);
		expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ evidence_version: 'seen' });
	});

	it('hides netting review for a demotion or a missing evidence version', async () => {
		const live = { ...active.live, cost_reviews_pending: 3 };
		const screen = renderPanel({ ...active, live });
		await screen.findByTestId('probation-panel');
		expect(screen.queryByRole('button', { name: /Check netted costs/ })).toBeNull();
		request.mockResolvedValueOnce({ ...active, live: { ...live, evidence_version: 'seen' },
			record: { ...active.record, state: 'demoting' } });
		await screen.rerender({ strategyId: 'S1', refreshKey: 'demoting' });
		await screen.findByText(/Being demoted/);
		expect(screen.queryByRole('button', { name: /Check netted costs/ })).toBeNull();
	});

	it.each([
		{ eligible: false, checks: [rejected], failing: [rejected] },
		{ eligible: true, checks: [{ ...rejected, ok: null }], failing: [] },
		{ eligible: true, checks: [], failing: [] },
		{ ...report, eligible: false },
	])('blocks pending, failed or inconsistent entry checks %#', async entry => {
		const screen = renderPanel({ ...paper, entry: { ...paper.entry, ...entry } });
		expect((await screen.findByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
		expect(screen.container.textContent).not.toMatch(/override|READY/);
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(request).toHaveBeenCalledOnce();
	});

	it('uses the measured failure detail and never instructs an override', async () => {
		const screen = renderPanel({ ...paper, entry: { ...paper.entry, eligible: false, checks: [rejected], failing: [rejected] } });
		expect((await screen.findByTestId('probation-entry')).textContent).toContain(rejected.detail);
		expect(screen.container.textContent).not.toMatch(/override/i);
	});

	it.each([
		[clear],
		[{ ...robust, passed_tests: undefined }],
		[{ ...robust, passed_tests: 'walk_forward' }],
		[{ ...robust, passed_tests: ['cost_stress', 'param_jitter', 'monte_carlo'] }],
		[{ ...robust, key: 'other' }],
		[robust, { ...robust, passed_tests: [] }],
	].map(checks => ({ checks })))('refuses a legacy ready label or ambiguous clearance and preserves diagnostics %#', async ({ checks }) => {
		const screen = renderPanel({ ...paper, entry: { ...paper.entry, checks } });
		const button = await screen.findByTestId('probation-start') as HTMLButtonElement;
		expect(button.disabled).toBe(true);
		expect(button.title).toContain('walk-forward pass');
		expect(screen.container.textContent).toContain('Check the backend version');
		expect(screen.container.textContent).not.toContain('READY');
		await fireEvent.click(screen.getByRole('button', { name: 'Show checks' }));
		expect(screen.container.textContent).toContain(checks[0].detail);
		expect(screen.container.textContent).toContain('Check the backend version');
		expect(request).toHaveBeenCalledOnce();
		request.mockResolvedValueOnce(paper);
		await fireEvent.click(screen.getByRole('button', { name: 'Refresh checks' }));
		await waitFor(() => expect((screen.getByTestId('probation-start') as HTMLButtonElement).disabled).toBe(false));
		expect(request.mock.calls.map(([path]) => path)).toEqual(Array(2).fill('/probation/strategies/S1'));
	});

	it.each([
		{ ...paper, strategy_id: 'S2' },
		{ ...paper, entry: { ...paper.entry, strategy_id: 'S2' } },
		{ ...paper, entry: { ...paper.entry, checks: [clear] } },
		{ ...paper, entry: { ...paper.entry, checks: [robust, rejected] } },
		{ ...paper, entry: { ...paper.entry, checks: [robust, { ...rejected, ok: null }] } },
		{ ...paper, entry_block: 'Paused' },
		active,
	])('checks each batch entry before posting and skips a blocked strategy %#', async (status) => {
		request.mockResolvedValueOnce(status);
		await expect(startProbation('S1', { confirm: 'PROBATION' })).rejects.toThrow();
		expect(request).toHaveBeenCalledExactlyOnceWith('/probation/strategies/S1');
	});

	it.each([undefined, { eligible: false, checks: [rejected], failing: [rejected] }])('requires graduation checks while keeping risk reductions available %#', async graduation => {
		const screen = renderPanel({ ...active, graduation });
		const button = await screen.findByRole('button', { name: /Graduate to full size/ });
		expect((button as HTMLButtonElement).disabled).toBe(true);
		for (const name of ['Pause entries', 'Demote to paper', 'Change size']) {
			expect((screen.getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(false);
		}
	});

	it.each([
		[paper, 'Start probation', 'PROBATION', 'start'],
		[active, 'Graduate to full size', 'GO LIVE', 'graduate'],
	] as const)('requires typed confirmation for $3 and only sends the reviewed operation', async (status, label, phrase, action) => {
		const screen = renderPanel(status);
		await fireEvent.click(await screen.findByRole('button', { name: label }));
		const submit = screen.getByTestId('typed-confirm-submit') as HTMLButtonElement;
		expect(submit.disabled).toBe(true);
		expect(screen.getByRole('dialog').textContent).toContain('S1');
		await fireEvent.input(screen.getByTestId('typed-confirm-phrase'), { target: { value: phrase } });
		request.mockResolvedValueOnce(active);
		await fireEvent.click(submit);
		await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
		expect(request).toHaveBeenCalledTimes(2);
		expect(request.mock.calls[1][0]).toBe('/probation/strategies/S1/' + action);
		expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ confirm: phrase });
	});

	it('clears a typed confirmation and reloads after a server recheck fails', async () => {
		const screen = renderPanel(paper);
		await fireEvent.click(await screen.findByTestId('probation-start'));
		await fireEvent.input(screen.getByTestId('typed-confirm-phrase'), { target: { value: 'PROBATION' } });
		request.mockRejectedValueOnce(new ApiError(409, 'Evidence changed', { detail: { message: 'Evidence changed', checks: [rejected] } }))
			.mockResolvedValueOnce({ ...paper, entry: { ...paper.entry, checks: [rejected], eligible: false, failing: [rejected] } });
		await fireEvent.click(screen.getByTestId('typed-confirm-submit'));
		await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
		expect((await screen.findByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
		expect(screen.container.textContent).toContain('Evidence changed');
		expect(request).toHaveBeenCalledTimes(3);
	});

	it('discards a pending confirmation when the strategy changes', async () => {
		const screen = renderPanel(paper);
		await fireEvent.click(await screen.findByTestId('probation-start'));
		await fireEvent.input(screen.getByTestId('typed-confirm-phrase'), { target: { value: 'PROBATION' } });
		request.mockResolvedValueOnce({ ...paper, strategy_id: 'S2' });
		await screen.rerender({ strategyId: 'S2' });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(request).toHaveBeenCalledTimes(2);
	});

	it('refuses an unrelated strategy status and lets the operator retry', async () => {
		const screen = renderPanel({ ...paper, strategy_id: 'unrelated' });
		const retry = await screen.findByRole('button', { name: 'Retry' });
		expect(screen.queryByTestId('probation-start')).toBeNull();
		request.mockResolvedValueOnce(paper);
		await fireEvent.click(retry);
		expect((await screen.findByTestId('probation-start') as HTMLButtonElement).disabled).toBe(false);
	});

	it.each([
		[45, null, false], [20, 'Reconcile the remaining open positions', true],
	] as const)('uses the current size ceiling of %i%% including ladder actions', async (max, reason, blocked) => {
		const screen = renderPanel({ ...active, max_size_pct: max, size_increase_block: reason });
		const resume = await screen.findByRole('button', { name: 'Resume ladder' }) as HTMLButtonElement;
		expect(resume.disabled).toBe(blocked);
		await fireEvent.click(screen.getByRole('button', { name: 'Change size' }));
		const input = screen.getByTestId('probation-size-input') as HTMLInputElement;
		const save = screen.getByRole('button', { name: 'Set size' }) as HTMLButtonElement;
		expect(input.max).toBe(String(max));
		await fireEvent.input(input, { target: { value: String(max + 1) } });
		expect(save.disabled).toBe(true);
		await fireEvent.input(input, { target: { value: '10' } });
		expect(save.disabled).toBe(false);
		request.mockResolvedValueOnce(active);
		await fireEvent.click(save);
		expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({ size_pct: 10 });
	});

	it.each([undefined, 0, 100])('blocks confirmation when starting size is invalid (%s)', async start_size_pct => {
		const screen = renderPanel({ ...paper, ladder: { ...paper.ladder, start_size_pct } });
		expect((await screen.findByTestId('probation-start') as HTMLButtonElement).disabled).toBe(true);
	});

	it('keeps graduated strategies linked to the live desk', async () => {
		const screen = renderPanel({ ...active, in_probation: false, record: { ...active.record, state: 'graduated' } });
		const link = await screen.findByRole('link', { name: /Review live positions/ });
		expect(link.getAttribute('href')).toBe('/live-trades');
		expect(screen.queryByTestId('probation-start')).toBeNull();
	});

	it('uses only exact strategy identifiers for probation actions', () => {
		for (const id of ['.', '..', '', ' S1', 'S1/other', 'S1\\other']) {
			expect(() => startProbation(id, { confirm: 'PROBATION' })).toThrow('strategy');
		}
		expect(request).not.toHaveBeenCalled();
	});

	it('never forwards unreviewed bypass fields in direct wrapper calls', async () => {
		const legacy = { confirm: 'PROBATION', bypass: true };
		request.mockResolvedValueOnce(paper);
		await startProbation('S1', legacy);
		await graduateProbation('S1', { ...legacy, confirm: 'GO LIVE' });
		expect(request.mock.calls.map(([path]) => path)).toEqual([
			'/probation/strategies/S1', '/probation/strategies/S1/start', '/probation/strategies/S1/graduate',
		]);
		expect(request.mock.calls.slice(1).map(([, options]) => JSON.parse(options.body))).toEqual([
			{ confirm: 'PROBATION' }, { confirm: 'GO LIVE' }
		]);
	});
});
