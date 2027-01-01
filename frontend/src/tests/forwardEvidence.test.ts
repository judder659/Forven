import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import DeskEvidence from '$lib/components/trading/desk/DeskEvidence.svelte';
import { fetchApi, LONG_TIMEOUT_MS } from '$lib/api/core';

vi.mock('$lib/api/core', async original => ({
	...(await original<typeof import('$lib/api/core')>()), fetchApi: vi.fn()
}));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

it('loads only on demand, separates estimates and requests a read-only funding proposal', async () => {
	vi.mocked(fetchApi).mockResolvedValueOnce({
		days: 90, generated_at: '2026-12-20T12:00:00Z', admissions: [], stops: [], quotes: {},
		desk: {counts: {measured: 1, estimated: 1}, usd: {measured: -10, estimated: 25}, gaps: {}, unresolved: []},
		funding: [{missing: 1, strategy_id: 'S1', reason: 'no_local_prints', example: 'E1'}],
		baseline: {}, workflow_counts: {}, policies: {counts: {}, arms: {}}, research: {task_hours: 0}, slippage: []
	}).mockResolvedValueOnce({trade_id: 'E1', status: 'proposal', proposed_funding_usd: 1.2});
	render(DeskEvidence);
	expect(fetchApi).not.toHaveBeenCalled();
	await fireEvent.click(screen.getByText('Load review'));
	expect(fetchApi).toHaveBeenCalledWith('/portfolio/forward-evidence', { timeoutMs: LONG_TIMEOUT_MS });
	expect(await screen.findByText('-$10.00')).toBeTruthy();
	expect(screen.getByText('$25.00')).toBeTruthy();
	expect(screen.queryByText('$15.00')).toBeNull();
	await fireEvent.click(screen.getByText('Check E1'));
	expect(await screen.findByText(/Proposed funding cost \$1.20/)).toBeTruthy();
	expect(fetchApi).toHaveBeenLastCalledWith('/portfolio/forward-evidence/funding/E1');
});

it('can retry after access errors', async () => {
	vi.mocked(fetchApi).mockRejectedValueOnce(new Error());
	render(DeskEvidence);
	await fireEvent.click(screen.getByText('Load review'));
	expect(await screen.findByRole('alert')).toBeTruthy();
	expect(screen.getByText('Load review').hasAttribute('disabled')).toBe(false);
});

it('distinguishes a retained grant from the rung and shows archived decisions without restore actions', async () => {
	vi.mocked(fetchApi).mockResolvedValueOnce({
		days: 90, generated_at: '2026-12-20T12:00:00Z', quotes: {},
		admissions: [{strategy_id:'A', asset:'ADA', state:'active', size_pct:25, retained_pct:100,
			increase_hold:'Fresh evidence required', issues:['missing_home_evidence']}],
		stops: [{id:'X', strategy_id:'A', asset:'ADA', at:'2026-12-01', reason:'nonpositive_take_profit_duration', close_reason:'take_profit'}],
		retirement_reviews: [{strategy_id:'B', flagged:['Y'], at:'2026-12-01', recorded_pct:31.1,
			threshold_pct:15, sensitivity_pct:0.17, disposition:'review_drawdown'}],
		desk: {counts:{}, usd:{}, gaps:{}, unresolved:[]}, funding:[], baseline:{}, workflow_counts:{},
		policies:{counts:{}, arms:{}}, research:{task_hours:0}, slippage:[]
	});
	render(DeskEvidence);
	await fireEvent.click(screen.getByText('Load review'));
	expect(await screen.findByText('Increase held')).toBeTruthy();
	expect(screen.getByText('100.00%')).toBeTruthy();
	expect(screen.getByText('active 25%')).toBeTruthy();
	expect(screen.getByText('Below threshold')).toBeTruthy();
	expect(screen.getByText('0.17%')).toBeTruthy();
	expect(screen.getByText(/nonpositive take profit duration/)).toBeTruthy();
	expect(screen.queryByRole('button', {name:/restore/i})).toBeNull();
});
