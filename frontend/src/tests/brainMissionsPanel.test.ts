import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import * as api from '$lib/api/brainMissions';
import BrainMissionsPanel from '$lib/components/agents/missions/BrainMissionsPanel.svelte';

vi.mock('$lib/api/brainMissions', () => ({
	getBrainMissions: vi.fn(),
	cancelBrainMission: vi.fn(),
	getBrainMemory: vi.fn(),
	getBrainGaps: vi.fn(),
	supplyGapSource: vi.fn(),
	challengeBrainMission: vi.fn(),
}));

describe('BrainMissionsPanel', () => {
	beforeEach(() => {
		vi.clearAllMocks();
		vi.mocked(api.getBrainMemory).mockResolvedValue({
			items: [],
			total: 0,
			pending_skeptic: 0,
		});
	});

	it('lists operator gaps and queues a local source for verification', async () => {
		vi.mocked(api.getBrainMissions).mockResolvedValueOnce({
			missions: [], active_count: 0, max_concurrent: 3, daily_used: 0, max_daily: null,
		});
		const item = {
			id: 'GAP-one', title: 'Open marks', status: 'operator', reason: 'Missing marks',
			plan: { reason: 'Verify the original ledger timestamps.', sources: ['trades:open'] },
			plan_model: 'fixture',
			missing_dataset: 'Complete ledger', missing_fields: ['pnl_usd'], updated_at: '2026-01-01',
			source: null, missions: ['BM-one'], job_id: null, task_id: null, decision_id: null, stopped: false,
		};
		vi.mocked(api.getBrainGaps).mockResolvedValue({ items: [item], total: 1, counts: { operator: 1 } });
		vi.mocked(api.supplyGapSource).mockResolvedValue({ status: 'pending' });
		render(BrainMissionsPanel, { props: { now: Date.now() } });
		await fireEvent.click(screen.getByRole('tab', { name: 'Data gaps' }));
		expect(await screen.findByText('Missing marks')).toBeVisible();
		expect(screen.getByText('Brain investigation · fixture')).toBeVisible();
		expect(screen.getByText('Verify the original ledger timestamps.')).toBeVisible();
		expect(screen.getByText('trades:open')).toBeVisible();
		await fireEvent.click(screen.getByText('Supply local evidence'));
		await fireEvent.input(screen.getByLabelText('Source for GAP-one'), { target: { value: 'workspace:ledger.md' } });
		await fireEvent.click(screen.getByText('Queue verification'));
		await waitFor(() => expect(api.supplyGapSource).toHaveBeenCalledWith(item, 'workspace:ledger.md'));
	});

	it('shows empty state with concurrent limit when no missions exist', async () => {
		vi.mocked(api.getBrainMissions).mockResolvedValueOnce({
			missions: [],
			active_count: 0,
			max_concurrent: 3,
			daily_used: 0,
			max_daily: null,
		});

		render(BrainMissionsPanel, { props: { now: Date.parse('2026-12-30T22:00:00Z') } });
		expect(await screen.findByText('0/3 active · 0 launched today')).toBeVisible();
		expect(screen.getByText(/open up to 3 concurrent investigations/i)).toBeVisible();
	});

	it('renders active Brain missions, linked task, and supports operator cancel', async () => {
		const activeMission: api.BrainResearchMission = {
			id: 'BM-123456789abc',
			title: 'Investigate BTC/ETH trend drawdown overlap',
			category: 'correlation',
			objective: 'Measure shared losing days across BTC and ETH trend strategies.',
			hypothesis: 'High cross-asset correlation drives simultaneous stops.',
			disproof: 'Shared losing days below 20%.',
			target_symbol: 'ETH/USDT',
			target_timeframe: '4h',
			assigned_agent: 'quant-researcher',
			task_id: 9991,
			task_status: 'running',
			brain_decision_id: 42,
			origin: 'brain',
			state: 'active',
			conclusion: null,
			created_at: '2026-12-30T21:45:00Z',
			updated_at: '2026-12-30T21:45:00Z',
			closed_at: null,
		};

		vi.mocked(api.getBrainMissions)
			.mockResolvedValueOnce({
				missions: [activeMission],
				active_count: 1,
				max_concurrent: 3,
				daily_used: 1,
				max_daily: null,
			})
			.mockResolvedValueOnce({
				missions: [{ ...activeMission, state: 'cancelled', conclusion: 'Cancelled by operator.' }],
				active_count: 0,
				max_concurrent: 3,
				daily_used: 1,
				max_daily: null,
			});
		vi.mocked(api.cancelBrainMission).mockResolvedValueOnce({
			mission: { ...activeMission, state: 'cancelled', conclusion: 'Cancelled by operator.' },
		});

		render(BrainMissionsPanel, {
			props: {
				now: Date.parse('2026-12-30T22:00:00Z'),
				names: { 'quant-researcher': 'Quant Researcher' },
			},
		});

		expect(await screen.findByText('Investigate BTC/ETH trend drawdown overlap')).toBeVisible();
		expect(screen.getByText('1/3 active · 1 launched today')).toBeVisible();
		expect(screen.getByText('ETH/USDT · 4h')).toBeVisible();
		expect(screen.getByText(/T09991/)).toBeVisible();

		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		await waitFor(() => expect(api.cancelBrainMission).toHaveBeenCalledWith('BM-123456789abc'));
		expect(await screen.findByText('0/3 active · 1 launched today')).toBeVisible();
	});

	it('switches to Knowledge base tab and runs a Skeptic check on pending findings', async () => {
		vi.mocked(api.getBrainMissions).mockResolvedValue({
			missions: [],
			active_count: 0,
			max_concurrent: 3,
			daily_used: 1,
			max_daily: null,
		});
		const pendingItem: api.BrainMemoryItem = {
			mission_id: 'BM-mem123456789',
			title: 'ETH volatility compression breakout',
			category: 'regime_coverage',
			target_symbol: 'ETH/USDT',
			target_timeframe: '4h',
			hypothesis: 'Compression precedes directional expansion.',
			disproof: 'Net return <= 0 after 2x costs.',
			verdict: 'completed',
			conclusion: 'Improved sideways net return by +3.1% over 62 closed trades.',
			skeptic_status: 'pending',
			skeptic_notes: null,
			skeptic_model: null,
			task_id: 9992,
			recorded_at: '2026-12-30T21:50:00Z',
			updated_at: '2026-12-30T21:50:00Z',
		};
		const reviewedItem: api.BrainMemoryItem = {
			...pendingItem,
			skeptic_status: 'reviewed',
			skeptic_notes: 'The sample supports this finding.',
			skeptic_model: 'gpt-6.2-sol',
			brain_feedback: {
				status: 'open', decision_id: 24, previous_id: 21,
				waiting: 'Waiting for an active mission slot.',
				evidence: [{ id: 'BM-abc', task_id: 9993, assigned_agent: 'quant-researcher',
					state: 'completed', status: 'reviewed', skeptic_status: 'reviewed', decision_id: 24 }],
				answer: {
					mission_id: pendingItem.mission_id, disposition: 'defer', quote: 'The sample supports this finding.',
					reason: 'Costs were missing.', effect: 'Hold the breakout claim.', next_step: 'Verify costs.',
				},
			},
		};
		vi.mocked(api.getBrainMemory)
			.mockResolvedValueOnce({ items: [pendingItem], total: 1, pending_skeptic: 1 })
			.mockResolvedValueOnce({ items: [reviewedItem], total: 1, pending_skeptic: 0 });
		vi.mocked(api.challengeBrainMission).mockResolvedValueOnce({ memory: reviewedItem });

		render(BrainMissionsPanel, { props: { now: Date.parse('2026-12-30T22:00:00Z') } });
		await fireEvent.click(await screen.findByRole('tab', { name: /Knowledge base/i }));
		expect(await screen.findByText('ETH volatility compression breakout')).toBeVisible();
		expect(screen.getByText('Skeptic · Awaiting review')).toBeVisible();
		await fireEvent.click(screen.getByRole('button', { name: 'Run Skeptic check' }));
		await waitFor(() => expect(api.challengeBrainMission).toHaveBeenCalledWith('BM-mem123456789'));
		expect(await screen.findByText(/The sample supports this finding/i)).toBeVisible();
		expect(screen.getByText(/gpt-6.2-sol/)).toBeVisible();
		expect(screen.getByRole('link', { name: /Brain decision #24/ })).toHaveAttribute('href', '/brain?tab=decisions&d_id=24');
		expect(screen.getByText('Hold the breakout claim.')).toBeVisible();
		expect(screen.getByText('Evidence still needed')).toBeVisible();
		expect(screen.getByRole('link', { name: /Evidence T09993/ })).toHaveAttribute('href', expect.stringContaining('/tasks/T09993'));
		expect(screen.getByText(/Waiting for an active mission slot/)).toBeVisible();
		await fireEvent.click(screen.getByText('Reason and next check'));
		expect(screen.getByText('Verify costs.')).toBeVisible();
		expect(screen.getByRole('link', { name: /Earlier decision #21/ })).toHaveAttribute('href', '/brain?tab=decisions&d_id=21');
	});

	it('refreshes blocked evidence watches and links the automatic revisit', async () => {
		vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
		try {
			vi.mocked(api.getBrainMissions).mockResolvedValue({
				missions: [], active_count: 0, max_concurrent: 3, daily_used: 1, max_daily: null,
			});
			const blocked: api.BrainMemoryItem = {
				mission_id: 'BM-blocked', title: 'Verify controls', category: 'correlation',
				target_symbol: null, target_timeframe: null, hypothesis: 'Overlap', disproof: 'No overlap',
				verdict: 'blocked', conclusion: 'Missing controls', skeptic_status: 'not_applicable',
				skeptic_notes: null, skeptic_model: null, task_id: 220,
				recorded_at: '2026-12-30T21:50:00Z', updated_at: '2026-12-30T21:50:00Z',
			};
			const stopped = { ...blocked, mission_id: 'BM-manual', task_id: 219, revisit: { stopped: 'Operator needed.' } };
			const repaired = {
				...blocked, mission_id: 'BM-repaired', task_id: 218, data_gap_ids: ['GAP-mark'],
				revisit: { stopped: 'Already rerun.', continued_task_id: 222 },
			};
			vi.mocked(api.getBrainMemory)
				.mockResolvedValueOnce({
					items: [{ ...blocked, revisit: { source: 'workspace:controls.md', waiting: 'Missing file.' } }, stopped, repaired],
					total: 3, pending_skeptic: 0,
				})
				.mockResolvedValueOnce({
					items: [{ ...blocked, revisit: { child_id: 'BM-new', task_id: 221 } }, stopped, repaired],
					total: 3, pending_skeptic: 0,
				});
			const panel = render(BrainMissionsPanel, { props: { now: Date.now(), initialTab: 'memory' } });
			expect(await screen.findByText(/Watching for evidence · Missing file/)).toBeVisible();
			expect(screen.getByText(/workspace:controls.md/)).toBeVisible();
			expect(screen.getByText(/Automatic revisit stopped · Operator needed/)).toBeVisible();
			expect(screen.getByText('Recorded data gaps')).toBeVisible();
			expect(screen.getByRole('button', { name: /GAP-mark/ })).toBeVisible();
			expect(screen.getByText('Already rerun.')).toBeVisible();
			expect(screen.getByText('Original block')).toBeVisible();
			expect(screen.getByRole('link', { name: /Audit continued in T00222/ }))
				.toHaveAttribute('href', expect.stringContaining('/tasks/T00222'));
			await vi.advanceTimersByTimeAsync(15_000);
			expect(await screen.findByRole('link', { name: /Automatic revisit T00221/ }))
				.toHaveAttribute('href', expect.stringContaining('/tasks/T00221'));
			expect(api.challengeBrainMission).not.toHaveBeenCalled();
			vi.mocked(api.getBrainGaps).mockResolvedValueOnce({ items: [], total: 0, counts: {} });
			await fireEvent.click(screen.getByRole('button', { name: /GAP-mark/ }));
			expect(api.getBrainGaps).toHaveBeenCalledWith('', 'GAP-mark', 0);
			panel.unmount();
		} finally {
			vi.useRealTimers();
		}
	});

	it('refreshes running reviews automatically and offers retry after failure', async () => {
		vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
		try {
			vi.mocked(api.getBrainMissions).mockResolvedValue({
				missions: [], active_count: 0, max_concurrent: 3, daily_used: 1, max_daily: null,
			});
			const running: api.BrainMemoryItem = {
				mission_id: 'BM-running', title: 'Test review', category: 'correlation',
				target_symbol: null, target_timeframe: null, hypothesis: 'Overlap', disproof: 'No overlap',
				verdict: 'inconclusive', conclusion: 'Observations', skeptic_status: 'running',
				skeptic_notes: null, skeptic_model: null, task_id: 220,
				recorded_at: '2026-12-30T21:50:00Z', updated_at: '2026-12-30T21:50:00Z',
			};
			vi.mocked(api.getBrainMemory)
				.mockResolvedValueOnce({ items: [running], total: 1, pending_skeptic: 0 })
				.mockResolvedValueOnce({
					items: [{ ...running, skeptic_status: 'failed' }], total: 1, pending_skeptic: 0,
				});
			const panel = render(BrainMissionsPanel, { props: { now: Date.now(), initialTab: 'memory' } });
			expect(await screen.findByText('Skeptic · Running')).toBeVisible();
			expect(screen.getByText('Inconclusive')).toBeVisible();
			expect(screen.getByText(/AI Skeptic reviews completed and inconclusive/i)).toBeVisible();
			expect(screen.queryByRole('button', { name: 'Run Skeptic check' })).toBeNull();
			await vi.advanceTimersByTimeAsync(15_000);
			expect(await screen.findByText('Skeptic · Failed')).toBeVisible();
			expect(screen.getByText(/No AI verdict received/)).toBeVisible();
			expect(screen.getByRole('button', { name: 'Retry Skeptic check' })).toBeVisible();
			expect(api.challengeBrainMission).not.toHaveBeenCalled();
			panel.unmount();
		} finally {
			vi.useRealTimers();
		}
	});
});

describe('mission navigation and refresh regressions', () => {
	const item = {
		id: 'GAP-review', title: 'Waiting gap', status: 'waiting', reason: 'Waiting for evidence',
		missing_dataset: 'Ledger', missing_fields: [], updated_at: '2026-12-30T21:50:00Z',
		source: null, missions: ['BM-waiting'], job_id: null, task_id: null, decision_id: null, stopped: false,
	};
	const mission: api.BrainResearchMission = {
		id: 'BM-act', title: 'Active mission', category: 'correlation', objective: 'Measure overlap', hypothesis: 'Positive',
		disproof: 'Negative', target_symbol: null, target_timeframe: null, assigned_agent: 'quant-researcher',
		task_id: null, task_status: null, brain_decision_id: null, origin: 'brain', state: 'active',
		conclusion: null, created_at: '2026-12-30T21:50:00Z', updated_at: '2026-12-30T21:50:00Z', closed_at: null,
	};
	const pending: api.BrainMemoryItem = {
		mission_id: 'BM-review', title: 'Waiting Skeptic review', category: 'correlation', target_symbol: null,
		target_timeframe: null, hypothesis: 'Overlap', disproof: 'No overlap', verdict: 'inconclusive',
		conclusion: 'Observations', skeptic_status: 'pending', skeptic_notes: null, skeptic_model: null, task_id: null,
		recorded_at: '2026-12-30T21:50:00Z', updated_at: '2026-12-30T21:50:00Z',
	};
	const reports = (missions: api.BrainResearchMission[]) => ({
		missions, active_count: missions.filter(m => m.state === 'active').length, max_concurrent: 3,
		daily_used: 1, max_daily: null,
	});
	const records = (...items: api.BrainMemoryItem[]) => ({ items, total: items.length, pending_skeptic: items.length });
	const gapPage = { items: [item], total: 1, counts: { waiting: 1 } };

	beforeEach(() => {
		vi.resetAllMocks();
		vi.mocked(api.getBrainMissions).mockResolvedValue(reports([mission]));
		vi.mocked(api.getBrainMemory).mockResolvedValue(records(pending));
		vi.mocked(api.getBrainGaps).mockResolvedValue(gapPage);
	});

	it('shows partial coverage without claiming a resolution', async () => {
		vi.mocked(api.getBrainGaps).mockResolvedValue({ ...gapPage, items: [{ ...item, field_checks: [
			{ fields: ['funding_rate'], source: 'aligned:funding:DOT/USDT@4h' },
			{ fields: ['open_interest'], reason: 'Missing observations' }
		] }] });
		const panel = render(BrainMissionsPanel, { props: { now: Date.now() } });
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		await fireEvent.click(await panel.findByText(/1 of 2 checks measured/));
		expect(panel.getByText('open_interest')).toBeVisible();
		expect(panel.getByText('funding_rate')).toBeVisible();
		expect(panel.getByText('Local measurements alone do not close a report.')).toBeVisible();
	});

	it('opens related reports separately and preserves the issue type filter', async () => {
		const group = { ...item, kind: 'market_data', group_id: 'feed', group_label: 'DOT funding', members: 2, open_members: 1 };
		vi.mocked(api.getBrainGaps).mockResolvedValue({ ...gapPage, items: [group], group_total: 1, report_total: 2 });
		const panel = render(BrainMissionsPanel, { props: { now: Date.now() } });
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		await panel.findByText('DOT funding');
		expect(panel.queryByText('Supply local evidence')).toBeNull();
		await fireEvent.change(panel.getByLabelText('Issue type'), { target: { value: 'market_data' } });
		const button = await panel.findByText('View 2 reports');
		vi.mocked(api.getBrainGaps).mockResolvedValueOnce({ ...gapPage, items: [item, { ...item, id: 'GAP-two', title: 'Verified gap', status: 'resolved' }] });
		await fireEvent.click(button);
		await panel.findByText('Verified gap');
		expect(api.getBrainGaps).toHaveBeenLastCalledWith('', '', 0, 'market_data', 'feed');
		expect(panel.getAllByText('Supply local evidence')).toHaveLength(1);
		await fireEvent.click(panel.getByText('← Back to groups'));
		await panel.findByText('DOT funding');
		expect(api.getBrainGaps).toHaveBeenLastCalledWith('', '', 0, 'market_data', '');
	});

	it('keeps the Missions list current when a cancel settles in Data gaps', async () => {
		let complete!: (value: { mission: api.BrainResearchMission }) => void;
		vi.mocked(api.cancelBrainMission).mockReturnValue(new Promise(resolve => { complete = resolve; }));
		const panel = render(BrainMissionsPanel, { props: { now: Date.now() } });
		await fireEvent.click(await panel.findByRole('button', { name: 'Cancel' }));
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		await panel.findByText('Waiting gap');
		const cancelled: api.BrainResearchMission = { ...mission, state: 'cancelled' };
		vi.mocked(api.getBrainMissions).mockResolvedValue(reports([cancelled]));
		complete({ mission: cancelled });
		await tick();
		await tick();
		await fireEvent.click(panel.getByRole('tab', { name: /^Missions/ }));
		expect(await panel.findByText('Cancelled')).toBeVisible();
		expect(panel.queryByRole('button', { name: 'Cancel' })).toBeNull();
	});

	it('retains a Data gaps draft when a previous Knowledge base search returns an error', async () => {
		const panel = render(BrainMissionsPanel, { props: { now: Date.now(), initialTab: 'memory' } });
		await panel.findByText('Waiting Skeptic review');
		let fail!: (err: Error) => void;
		vi.mocked(api.getBrainMemory).mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
		await fireEvent.click(panel.getByRole('button', { name: 'Search' }));
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		await panel.findByText('Waiting gap');
		await fireEvent.click(panel.getByText('Supply local evidence'));
		const draft = panel.getByLabelText('Source for GAP-review');
		await fireEvent.input(draft, { target: { value: 'workspace:new-draft.md' } });
		fail(new Error('Knowledge base unavailable'));
		await tick();
		await tick();
		expect(panel.getByLabelText('Source for GAP-review')).toBe(draft);
		expect(draft).toHaveValue('workspace:new-draft.md');
	});

	it('does not filter out a waiting review until the operator submits the search', async () => {
		vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
		try {
			vi.mocked(api.getBrainMemory).mockImplementation(async query => query ? records() : records(pending));
			const panel = render(BrainMissionsPanel, { props: { now: Date.now(), initialTab: 'memory' } });
			await panel.findByText('Waiting Skeptic review');
			await fireEvent.input(panel.getByLabelText('Search mission knowledge base'), { target: { value: 'unfinished query' } });
			await vi.advanceTimersByTimeAsync(15_000);
			expect(api.getBrainMemory).toHaveBeenLastCalledWith('');
			expect(panel.getByText('Waiting Skeptic review')).toBeVisible();
			panel.unmount();
		} finally {
			vi.useRealTimers();
		}
	});

	it('keeps a replacement draft typed before a source acknowledgement', async () => {
		let complete!: (value: { status: string }) => void;
		vi.mocked(api.supplyGapSource).mockReturnValue(new Promise(resolve => { complete = resolve; }));
		const panel = render(BrainMissionsPanel, { props: { now: Date.now() } });
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		await panel.findByText('Waiting gap');
		await fireEvent.click(panel.getByText('Supply local evidence'));
		const draft = panel.getByLabelText('Source for GAP-review');
		await fireEvent.input(draft, { target: { value: 'workspace:sent.md' } });
		await fireEvent.click(panel.getByRole('button', { name: 'Queue verification' }));
		expect(api.supplyGapSource).toHaveBeenCalledWith(item, 'workspace:sent.md');
		await fireEvent.input(draft, { target: { value: 'workspace:replacement.md' } });
		vi.mocked(api.getBrainGaps).mockResolvedValue({ ...gapPage, items: [] });
		complete({ status: 'pending' });
		await panel.findByText('No matching gaps.');
		vi.mocked(api.getBrainGaps).mockResolvedValue(gapPage);
		await fireEvent.click(panel.getByRole('button', { name: 'Refresh' }));
		await panel.findByText('Waiting gap');
		await fireEvent.click(panel.getByText('Supply local evidence'));
		expect(panel.getByLabelText('Source for GAP-review')).toHaveValue('workspace:replacement.md');
	});

	it('ignores a slow gap jump after returning to the unfiltered list', async () => {
		let complete!: (value: api.GapPage) => void;
		vi.mocked(api.getBrainMemory).mockResolvedValue(records({ ...pending, data_gap_ids: [item.id] }));
		vi.mocked(api.getBrainGaps)
			.mockReturnValueOnce(new Promise(resolve => { complete = resolve; }))
			.mockResolvedValue({ ...gapPage, items: [{ ...item, id: 'GAP-next', title: 'Current gap list' }] });
		const panel = render(BrainMissionsPanel, { props: { now: Date.now(), initialTab: 'memory' } });
		await fireEvent.click(await panel.findByRole('button', { name: /GAP-review/ }));
		expect(api.getBrainGaps).toHaveBeenLastCalledWith('', item.id, 0);
		await fireEvent.click(panel.getByRole('tab', { name: 'Data gaps' }));
		expect(await panel.findByText('Current gap list')).toBeVisible();
		expect(panel.getByLabelText('Search data gaps')).toHaveValue('');
		complete(gapPage);
		await tick();
		await tick();
		expect(panel.getByText('Current gap list')).toBeVisible();
		expect(panel.queryByText('Waiting gap')).toBeNull();
	});
});
