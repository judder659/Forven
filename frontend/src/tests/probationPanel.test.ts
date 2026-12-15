import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import { graduateProbation, startProbation } from '$lib/api/probation';
import ProbationPanel from '$lib/components/probation/ProbationPanel.svelte';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async (original) => ({ ...(await original<typeof import('$lib/api/core')>()), fetchApi: request }));

const clear = { key: 'live_result', label: 'Live result', ok: true, detail: 'Measured' };
const rejected = { key: 'deflated_sharpe', label: 'Deflated Sharpe', ok: false, detail: 'Below the required confidence', bypassable: true };
const report = { eligible: true, checks: [clear], failing: [] };
const base = {
	strategy_id: 'S1', record: null, skips: [], automation: { auto_entry: false, auto_graduate: false, auto_demote: false },
	ladder: { start_size_pct: 20, step_size_pct: 45, graduate_trades: 15 },
};
const paper = {
	...base, stage: 'paper', in_probation: false,
	entry: { ...report, need_trades: 4, confirmation: { matched: 4 }, notes: [] },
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
		await startProbation('S1', legacy);
		await graduateProbation('S1', { ...legacy, confirm: 'GO LIVE' });
		expect(request.mock.calls.map(([, options]) => JSON.parse(options.body))).toEqual([
			{ confirm: 'PROBATION' }, { confirm: 'GO LIVE' }
		]);
	});
});
