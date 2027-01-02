import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
import ActiveMissions from '$lib/components/agents/ActiveMissions.svelte';

const api = vi.hoisted(() => ({ list: vi.fn(), detail: vi.fn() }));
vi.mock('$lib/api/researchMissions', () => ({
	listResearchMissions: api.list,
	getResearchMission: api.detail,
}));

const mission = {
	id: 'm1', objective: 'Does the volume filter help?', state: 'active',
	market: 'BTC/USDT', timeframe: '4h', source: 'local',
	experiments: [{
		control: 'Ordinary entries', claim: 'Test volume', revision: 1,
		runs: [{ status: 'measured' }, { status: 'in_progress' }],
	}],
	attempts: [], next_action: 'Inspect the later period.',
};

const now = Date.parse('2026-12-30T23:59:00Z');
const mainnet: MainnetResearchStatus = {
	enabled: true, active: true, investigating: true, version: 3, hold: null, pending: false,
	start_context: null, next_check: null, previous: null, last_check: null, expires_at: null,
	automation: { enabled: true, state: 'reviewing', detail: 'One review reserved.', tokens: null,
		task_id: null, model: 'Test reviewer', next_check: null, estimated_microusd: null, expires_at: null },
	report: {
		start: '', end: '', live_unverified: null, live_verified: null, paper_members: null, findings: [],
		study: {
			title: 'Receipt coverage', key: 'live:receipts', state: 'waiting', evidence: '3 prior verified closes',
			started_at: '2026-12-27T11:00:00Z', due_at: '2027-01-04T00:00:00Z', control: 'Last full week',
			test: 'The new week', evidence_digest: 'a', conclusion: 'Collecting data', options: [],
		},
	},
};

beforeEach(() => {
	vi.resetAllMocks();
	api.list.mockResolvedValue({ items: [mission], next_cursor: null, enabled: true });
});
afterEach(cleanup);

describe('Agent overview missions', () => {
	it('reads only active missions and loads measurements on demand', async () => {
		const open = vi.fn();
		api.detail.mockResolvedValue({ ...mission, state: 'completed', experiments: [{
			...mission.experiments[0],
			report: { control: { net_pct: 0, trades: 32, marked_open: 0 }, proposed: { net_pct: null, trades: 10 },
				summary: 'Incomplete sample.' }
		}] });
		render(ActiveMissions, { props: { now }, events: { open } });
		const row = await screen.findByRole('button', { name: /Does the volume/ });
		expect(api.list).toHaveBeenCalledWith('active');
		expect(row).toHaveTextContent('Backtesting');
		expect(row).toHaveTextContent('1 of 2 comparisons measured');
		expect(api.detail).not.toHaveBeenCalled();
		await fireEvent.click(row);
		const dialog = within(await screen.findByRole('dialog'));
		expect(api.detail).toHaveBeenCalledWith('m1');
		expect(await dialog.findByText('Completed')).toBeInTheDocument();
		expect(dialog.getByText('0%')).toBeInTheDocument();
		expect(dialog.getByText('Unavailable')).toBeInTheDocument();
		expect(dialog.getByText(/32 closes · 0 marked open/)).toBeInTheDocument();
		expect(dialog.getByText(/10 trade records/)).toBeInTheDocument();
		await fireEvent.click(dialog.getByRole('button', { name: /Open mission/ }));
		expect(open).toHaveBeenCalledWith(expect.objectContaining({ detail: 'm1' }));
	});

	it('keeps a study and a separate discovery grant distinct from the mission count', async () => {
		const count = vi.fn(), controls = vi.fn();
		const view = render(ActiveMissions, { props: { now, mainnet }, events: { count, mainnet: controls } });
		await waitFor(() => expect(count).toHaveBeenCalledWith(expect.objectContaining({ detail: 1 })));
		const study = screen.getByRole('button', { name: /Receipt coverage/ });
		expect(study).toHaveTextContent('2 of 7 UTC days elapsed');
		await fireEvent.click(study);
		expect(screen.getByText('3 prior verified closes')).toBeInTheDocument();
		await fireEvent.click(screen.getByRole('button', { name: /View mainnet research/ }));
		expect(controls).toHaveBeenCalledOnce();
		await fireEvent.click(screen.getByRole('button', { name: /Strategy discovery/ }));
		expect(screen.getByText('One review reserved.')).toBeInTheDocument();
		expect(api.detail).not.toHaveBeenCalled();
		await view.rerender({ mainnet: { ...mainnet, active: false } });
		expect(screen.queryByRole('button', { name: /Receipt coverage/ })).toBeNull();
		expect(screen.queryByText('One review reserved.')).toBeNull();
	});

	it('separates elapsed days from receipt coverage and withholds stale progress on hold', async () => {
		const report = { ...mainnet.report!, live_verified: 0, live_unverified: 3 };
		const view = render(ActiveMissions, { now, mainnet: { ...mainnet, report } });
		const study = await screen.findByRole('button', { name: /Receipt coverage/ });
		expect(study).toHaveTextContent('0 of 3 verified');
		expect(study).toHaveTextContent('2 of 7 UTC days elapsed');
		await view.rerender({ mainnet: { ...mainnet, hold: 'Pending reconciliation' } });
		expect(study).toHaveTextContent('On hold');
		expect(study).not.toHaveTextContent('days elapsed');
		expect(study).not.toHaveTextContent('verified');
	});

	it('shows valid results per hour for a settings replay instead of a trade return', async () => {
		const settings = { ...mission, subject: 'setting', objective: 'Raise creation capacity?', market: null, timeframe: null };
		api.list.mockResolvedValue({ items: [settings], next_cursor: null, enabled: true });
		api.detail.mockResolvedValue({ ...settings, experiments: [{
			control: 'Two tasks', claim: 'Four tasks', report: {
				subject: 'setting', primary: {
					baseline: { effective_limit: 2, valid_per_hour: 5, valid: 10 },
					variant: { effective_limit: 4, valid_per_hour: 6, valid: 12 }
				}
			}
		}] });
		render(ActiveMissions, { now });
		await fireEvent.click(await screen.findByRole('button', { name: /Raise creation capacity/ }));
		const dialog = within(await screen.findByRole('dialog'));
		expect(await dialog.findByText(/Valid results per hour/)).toBeInTheDocument();
		expect(dialog.getByText(/12 valid results/)).toBeInTheDocument();
		expect(dialog.queryByText(/Net return/)).toBeNull();
	});

	it('combines refreshes in flight and avoids an exact count for a partial page', async () => {
		let finish!: () => void;
		api.list.mockReturnValueOnce(new Promise(resolve => {
			finish = () => resolve({ items: [mission], next_cursor: 'cursor', enabled: false });
		}));
		const count = vi.fn(), capability = vi.fn();
		const view = render(ActiveMissions, { props: { now }, events: { count, capability } });
		const pending = view.component.refresh();
		expect(api.list).toHaveBeenCalledOnce();
		finish();
		await pending;
		expect(await screen.findByText('1+')).toBeInTheDocument();
		expect(count).toHaveBeenCalledWith(expect.objectContaining({ detail: 0 }));
		expect(capability).toHaveBeenCalledWith(expect.objectContaining({ detail: false }));
	});

	it('clears stale private results on denied refresh', async () => {
		api.detail.mockResolvedValue(mission);
		const view = render(ActiveMissions, { now });
		await fireEvent.click(await screen.findByRole('button', { name: /Does the volume/ }));
		await screen.findByText('Inspect the later period.');
		api.list.mockRejectedValueOnce(new ApiError(403, 'private'));
		await view.component.refresh();
		expect(await screen.findByText(/Operator access/)).toBeInTheDocument();
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(screen.queryByText(mission.objective)).toBeNull();
	});

	it('discards a late list read after a detail read loses access', async () => {
		const view = render(ActiveMissions, { now });
		const row = await screen.findByRole('button', { name: /Does the volume/ });
		let finish!: () => void;
		api.list.mockReturnValueOnce(new Promise(resolve => {
			finish = () => resolve({ items: [mission], next_cursor: null, enabled: true });
		}));
		api.detail.mockRejectedValueOnce(new ApiError(401, 'private'));
		const pending = view.component.refresh();
		await fireEvent.click(row);
		await screen.findByText(/Operator access/);
		finish();
		await pending;
		expect(screen.queryByText(mission.objective)).toBeNull();
	});
});
