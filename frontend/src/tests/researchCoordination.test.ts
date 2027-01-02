import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
import type { ShadowQueue } from '$lib/api/researchCoordination';
import type { MissionPage } from '$lib/api/researchMissions';
import MissionsView from '$lib/components/agents/missions/MissionsView.svelte';
import ShadowCoordination from '$lib/components/agents/missions/ShadowCoordination.svelte';

const api = vi.hoisted(() => ({ request: vi.fn(), missions: vi.fn() }));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/api/core', async original => ({
	...await original<typeof import('$lib/api/core')>(), fetchApi: api.request,
}));
vi.mock('$lib/api/researchMissions', async original => ({
	...await original<typeof import('$lib/api/researchMissions')>(), listResearchMissions: api.missions,
}));

const page: MissionPage = {
	items: [], next_cursor: null, enabled: true, disabled_reason: null,
	capability: {
		claim: 'Question', control: 'Control', market: 'BTC/USDT', timeframe: '4h', rule_digest: 'a'.repeat(64),
		provider: 'local_fixture', fixture_tokens: 16, minimum_trades: 30, description: 'Demo', sources: ['synthetic'],
	},
};
const empty: ShadowQueue = { mode: 'shadow', pending: 0, leased: 0, failed: 0, delivered: 0, has_more: false, items: [] };
const checked: ShadowQueue = {
	...empty, has_more: true, delivered: 1, failed: 1,
	items: [{
		id: 11, event: 'Mission completed', source: 'mission', version: 3, mission_id: 'm1', state: 'delivered',
		attempts: 1, created_at: '2026-12-12T00:00:00Z',
		decision: {
			action: 'stop', reason: 'Comparison complete.', spent_microusd: 12500, reserved_microusd: null,
			evidence_count: 3, unresolved_count: 2,
		},
	}, {
		id: 10, source: 'observation', version: 1, mission_id: null, state: 'failed', attempts: 3,
		created_at: '2026-12-11T00:00:00Z', decision: null,
	}],
};
const path = '/research/coordination';
const post = [path + '/replay', { method: 'POST' }];
const button = (name: string) => screen.getByRole('button', { name });
const toggle = () => fireEvent.click(button('Shadow coordination'));
const check = () => fireEvent.click(button('Check next batch'));
const open = async () => {
	render(ShadowCoordination, { onDenied: vi.fn() });
	await toggle();
};
beforeEach(() => {
	api.request.mockReset().mockResolvedValue(empty);
	api.missions.mockReset().mockResolvedValue(page);
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

describe('Shadow coordination', () => {
	it('requires an enabled mission page and explicit capability, reads on demand and clears on rollback', async () => {
		const view = render(MissionsView, { missionId: null });
		await screen.findByText('No saved missions yet.');
		const panel = () => screen.queryByRole('region', { name: 'Shadow coordination' });
		expect(panel()).toBeNull();
		const capability = { ...page.capability, coordination_shadow: true };
		api.missions.mockResolvedValueOnce({ ...page, capability, enabled: false });
		await view.component.refresh();
		expect(panel()).toBeNull();
		api.missions.mockResolvedValueOnce({ ...page, capability });
		await view.component.refresh();
		expect(panel()).toBeVisible();
		expect(api.request).not.toHaveBeenCalled();
		api.request.mockResolvedValueOnce(checked);
		await toggle();
		await screen.findByText(/Comparison complete/);
		await view.component.refresh();
		expect(panel()).toBeNull();
		expect(screen.queryByText(/Comparison complete/)).toBeNull();
	});

	it('supports missed history on an empty queue and separates mission charges from shadow decisions', async () => {
		await open();
		await screen.findByText(/No events in the queue/);
		api.request.mockResolvedValueOnce(checked);
		await check();
		expect(api.request.mock.calls).toEqual([[path], post]);
		expect(await screen.findByText('Stop')).toBeVisible();
		expect(screen.getByText(/Mission completed · v3/)).toBeVisible();
		expect(screen.getByText(/Spent \$0.0125 · Reserved Unconfirmed · Evidence 3 · Unresolved 2/)).toBeVisible();
		expect(screen.getByRole('link', { name: 'Open mission m1' })).toHaveAttribute('href', '/agents?tab=missions&missionId=m1');
		expect(screen.getByText(/More history to check/)).toBeVisible();
		expect(screen.getByText(/Failed events need review/)).toBeVisible();
		expect(screen.getByText(/Failed · No shadow decision/)).toBeVisible();
	});

	it('distinguishes a past scheduled check from a running service and never schedules on read', async () => {
		const observed = {
			...empty, clock: { enabled: false, last_check: '2026-12-30T00:00:00Z', last_result: 'checked', next_check: '2026-12-30T00:05:00Z' },
			queue_check: { state: 'waiting', first_at: '2026-12-30T00:00:00Z', last_at: '2026-12-30T00:01:00Z' },
		};
		api.request.mockResolvedValueOnce(observed);
		await open();
		expect(await screen.findByText(/Last scheduled check · Checked/)).toBeVisible();
		expect(screen.getByText(/Next eligible time · 2026-12-30 00:05:00 UTC/)).toBeVisible();
		expect(screen.getByText(/Waiting for a matching observation/)).toBeVisible();
		api.request.mockResolvedValueOnce({ ...observed, queue_check: {
			...observed.queue_check, state: 'confirmed', reason: 'Review the earlier study first.',
		} });
		await fireEvent.click(button('Refresh queue'));
		expect(await screen.findByText(/Review the earlier study first/)).toBeVisible();
		api.request.mockResolvedValueOnce({ ...observed, queue_check: { ...observed.queue_check, state: 'stale' } });
		await fireEvent.click(button('Refresh queue'));
		expect(await screen.findByText(/observations are out of date/)).toBeVisible();
		expect(screen.queryByText(/Review the earlier study first/)).toBeNull();
		expect(api.request.mock.calls).toEqual([[path], [path], [path]]);
	});

	it('shows a damaged source without inventing a date or revision', async () => {
		api.request.mockResolvedValueOnce({
			...empty, failed: 1,
			items: [{ ...checked.items[1], created_at: null, version: null, event: 'Unverified event time or version' }],
		});
		await open();
		const row = await screen.findByRole('listitem');
		expect(row).toHaveTextContent('Unverified event time or version · #10');
		expect(row).toHaveTextContent('Unavailable');
		expect(row).not.toHaveTextContent('vnull');
	});

	it('keeps one batch in flight and only refreshes after closing and reopening it', async () => {
		let finish!: (page: ShadowQueue) => void;
		await open();
		api.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
		await check();
		await check();
		await toggle();
		await toggle();
		await fireEvent(window, new Event('focus'));
		expect(button('Check next batch')).toBeDisabled();
		expect(api.request.mock.calls).toEqual([[path], post]);
		finish(checked);
		await screen.findByText(/No events in the queue/);
		expect(screen.queryByText(/Comparison complete/)).toBeNull();
		expect(api.request.mock.calls).toEqual([[path], post, [path]]);
	});

	it('requires a read after an interrupted replay and never replays on refresh', async () => {
		await open();
		api.request.mockRejectedValueOnce(new ApiOutcomeUnknownError('POST', path + '/replay'));
		await check();
		expect(await screen.findByRole('alert')).toHaveTextContent('Batch result unconfirmed');
		expect(button('Check next batch')).toBeDisabled();
		api.request.mockResolvedValueOnce(checked);
		await fireEvent.click(button('Refresh queue'));
		await screen.findByText(/Comparison complete/);
		expect(api.request.mock.calls).toEqual([[path], post, [path]]);
	});

	it('discards a delayed response after the page was hidden and the switch disabled', async () => {
		let finish!: (page: ShadowQueue) => void;
		api.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
			.mockRejectedValueOnce(new ApiError(503, 'Private detail'));
		await open();
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		await fireEvent(document, new Event('visibilitychange'));
		hidden.mockRestore();
		await fireEvent(document, new Event('visibilitychange'));
		finish(checked);
		expect(await screen.findByRole('alert')).toHaveTextContent('Shadow coordination is unavailable');
		expect(screen.queryByText(/Private detail|Comparison complete/)).toBeNull();
		expect(button('Check next batch')).toBeDisabled();
		expect(api.request.mock.calls).toEqual([[path], [path]]);
	});

	it('discards operator-only content after a denial', async () => {
		api.missions.mockResolvedValue({ ...page, capability: { ...page.capability, coordination_shadow: true } });
		api.request.mockResolvedValueOnce(checked).mockRejectedValueOnce(new ApiError(403, 'Private reason'));
		render(MissionsView, { missionId: null });
		await screen.findByText('No saved missions yet.');
		await toggle();
		await screen.findByText(/Comparison complete/);
		await fireEvent.click(button('Refresh queue'));
		await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Operator access is required'));
		expect(screen.queryByText(/Private reason|Comparison complete/)).toBeNull();
		expect(screen.queryByRole('region', { name: 'Shadow coordination' })).toBeNull();
	});
});
