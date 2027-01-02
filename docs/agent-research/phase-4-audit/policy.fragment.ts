
// Audit probes. Append to the snapshot's researchPolicy.test.ts in an isolated copy.
describe('Phase 4 audit snapshot', () => {
	it('disables Stop while an ordinary status refresh is pending', async () => {
		await open();
		expect(button('Stop research')).toBeEnabled();
		let done!: (value: ResearchReport) => void;
		api.request.mockReturnValueOnce(new Promise(resolve => { done = resolve; }));
		await click('Refresh research');
		expect(button('Stop research')).toBeDisabled();
		await click('Stop research');
		expect(api.request.mock.calls).toEqual([[path], [path]]);
		done(report);
		await waitFor(() => expect(button('Stop research')).toBeEnabled());
	});

	it('keeps the old setting in expanded history after a successful overview refresh', async () => {
		const item = { ...pending, scope: 'queue_replay', state: 'completed', mission_id: 'm1',
			actionable: false, outcome: 'contradicted' };
		const detail = (current: number) => ({ ...item, history: [], usage: null, assignment: null,
			setting_diff: { setting: 'max_in_flight', baseline: 2, variant: 4, current, stale: current !== 2,
				uncertainty: 'Simulated.', rollback: 'Review previous settings.' } });
		api.request.mockResolvedValueOnce({ ...report, items: [item] }).mockResolvedValueOnce(detail(2))
			.mockResolvedValueOnce({ ...report, items: [item] }).mockResolvedValueOnce(detail(3));
		await open();
		await click('Decision history');
		await screen.findByText(/Current value · 2/);
		await click('Refresh research');
		await waitFor(() => expect(button('Refresh research')).toBeEnabled());
		expect(screen.getByText(/Current value · 2/)).toBeVisible();
		expect(screen.queryByText(/Do not apply this result/)).toBeNull();
		expect(api.request.mock.calls).toHaveLength(3);
		await click('Hide history');
		await click('Decision history');
		expect(await screen.findByText(/Current value · 3/)).toBeVisible();
		expect(screen.getByText(/Do not apply this result/)).toBeVisible();
	});

	it('hides decline when the assigned worker becomes unavailable', async () => {
		api.request.mockResolvedValueOnce({ ...report, items: [
			{ ...pending, actionable: false, reason: 'No eligible worker or shared slot.' },
		] });
		await open();
		expect(screen.queryByRole('button', { name: 'Accept research' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Decline research' })).toBeNull();
	});
});
