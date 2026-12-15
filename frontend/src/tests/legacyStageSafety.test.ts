import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { getDashboardOverview } from '$lib/api/dashboard';
import { promoteForvenStrategy } from '$lib/api/forven';
import { transitionStage } from '$lib/api/lifecycle';
import StageControl from '$lib/components/strategy/StageControl.svelte';
import RowMenu from '$lib/components/forge/RowMenu.svelte';
import { lifecycleStageLabel, normalizeLifecycleStage } from '$lib/utils/lifecyclePresentation';
import { normalizeStage } from '$lib/utils/strategy';

beforeEach(() => {
	// jsdom lacks the native dialog actions. Focus trapping is covered in Chromium.
	const dialog = HTMLDialogElement.prototype;
	const previous = { showModal: dialog.showModal, close: dialog.close };
	dialog.showModal = function () { this.open = true; };
	dialog.close = function () { this.open = false; };
	return () => { Object.assign(dialog, previous); };
});

afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

const retired = ['review', 'ceo_review', 'ceoreview', 'ceo-review'];
const pipelineStages = ['quick_screen', 'gauntlet', 'paper', 'live_graduated'].map(key => ({
	key, label: lifecycleStageLabel(key)
}));
const receipt = {
	ok: true, strategy_id: 'S1', from_status: 'gauntlet', to_status: 'paper', updated_at: '2026-10-12T01:02:03Z'
};

function respondWith(payload: unknown) {
	const request = vi.fn(async (_url: string, _options: RequestInit) => Response.json(payload));
	vi.stubGlobal('fetch', request);
	return request;
}

describe('stage safety', () => {
	it.each(retired)('never counts an old %s request as live evidence', alias => {
		expect(normalizeStage(alias)).toBe('quick_screen');
		expect(normalizeLifecycleStage(alias.toUpperCase())).toBe('quick_screen');
		expect(lifecycleStageLabel(alias)).toBe('Quick Screen');
	});

	it('counts genuine live deployments separately in the older dashboard response', async () => {
		vi.stubGlobal('fetch', vi.fn(async (url: string) => {
			if (url.endsWith('/dashboard/overview')) return Response.json({}, { status: 404 });
			if (url.endsWith('/dashboard')) return Response.json({});
			if (url.endsWith('/forven/strategies')) return Response.json(
				[...retired, 'deployed', 'live_graduated'].map(status => ({ status }))
			);
			throw new Error(url);
		}));
		expect((await getDashboardOverview()).lifecycle_counts).toEqual({ quick_screen: 4, live_graduated: 2 });
	});

	it.each([...retired, '', 'unknown', 'deployed', 'live', 'live_graduated', 'probation'])(
		'refuses %s through the general stage editor before any request', async target => {
			const request = respondWith(receipt);
			await expect(transitionStage('S1', target)).rejects.toThrow(/probation|stage/i);
			await expect(promoteForvenStrategy('S1', target)).rejects.toThrow(/probation|stage/i);
			expect(request).not.toHaveBeenCalled();
		}
	);

	it('sends the reviewed stage and uses the regular gate for a manual change', async () => {
		const request = respondWith(receipt);
		await expect(transitionStage('S1', 'paper_trading', 'Ready', 'manual', 'gauntlet'))
			.resolves.toEqual({ ok: true, from: 'gauntlet', to: 'paper', strategy_id: 'S1' });
		expect(JSON.parse(String(request.mock.calls[0][1].body))).toMatchObject({
			from_status: 'gauntlet', to_status: 'paper', reason: 'Ready', force: false, override: false
		});
	});

	it.each([{}, { ok: true }, { ...receipt, ok: 'true' }, { ...receipt, strategy_id: 'S2' },
		{ ...receipt, from_status: 'quick_screen' }, { ...receipt, to_status: 'live_graduated' },
		{ ...receipt, updated_at: '' }])('refuses a missing or mismatched receipt %o', async payload => {
		respondWith(payload);
		await expect(promoteForvenStrategy('S1', 'paper', { fromStatus: 'gauntlet' })).rejects.toThrow(/refresh/i);
	});

	it('allows a confirmed reduction in exposure and a separate revival without an override', async () => {
		const request = respondWith({ ...receipt, from_status: 'live_graduated' });
		await expect(transitionStage('S1', 'paper', '', 'manual', 'deployed')).resolves.toMatchObject({ to: 'paper' });
		expect(JSON.parse(String(request.mock.calls[0][1].body))).toMatchObject({ from_status: 'live_graduated', force: false });
		respondWith({ ...receipt, from_status: 'archived', to_status: 'quick_screen' });
		await expect(transitionStage('S1', 'researching', '', 'manual', 'archived')).resolves.toMatchObject({ to: 'quick_screen' });
	});

	it('routes an approval requirement to the queue and never retries with an override', async () => {
		const request = respondWith({ ok: false, error: 'Review evidence', reason_code: 'operator_approval_required', approval_id: 27 });
		render(StageControl, { props: { strategyId: 'S1', currentStage: 'gauntlet', pipelineStages } });
		await fireEvent.click(screen.getByTestId('stage-control-toggle'));
		expect(screen.queryByTestId('stage-option-live_graduated')).toBeNull();
		await fireEvent.click(screen.getByTestId('stage-option-paper'));
		await fireEvent.click(screen.getByTestId('stage-control-confirm'));
		const reason = await screen.findByTestId('stage-control-block-reason');
		expect(reason.textContent).toContain('Review evidence');
		expect(reason.textContent).toContain('27');
		expect(reason.querySelector('a')?.getAttribute('href')).toBe('/approval');
		expect(screen.queryByTestId('stage-control-override')).toBeNull();
		expect(request).toHaveBeenCalledTimes(1);
		expect(JSON.parse(String(request.mock.calls[0][1].body))).toMatchObject({ force: false, override: false });
	});

	it('only offers adjacent promotions and points paper users to probation', async () => {
		const { rerender } = render(StageControl, { props: { strategyId: 'S1', currentStage: 'quick_screen', pipelineStages } });
		await fireEvent.click(screen.getByTestId('stage-control-toggle'));
		expect(screen.getByTestId('stage-option-gauntlet')).toBeTruthy();
		expect(screen.queryByTestId('stage-option-paper')).toBeNull();
		await rerender({ strategyId: 'S1', currentStage: 'paper', pipelineStages });
		expect(screen.queryByTestId('stage-control-panel')).toBeNull();
		await fireEvent.click(screen.getByTestId('stage-control-toggle'));
		expect(screen.queryByTestId('stage-option-live_graduated')).toBeNull();
		expect(screen.getByText(/probation checks/i)).toBeTruthy();
	});

	it('does not apply a pending selection to a different strategy on navigation', async () => {
		const { rerender } = render(StageControl, { props: { strategyId: 'S1', currentStage: 'quick_screen', pipelineStages } });
		await fireEvent.click(screen.getByTestId('stage-control-toggle'));
		await fireEvent.click(screen.getByTestId('stage-option-gauntlet'));
		await rerender({ strategyId: 'S2', currentStage: 'quick_screen', pipelineStages });
		expect(screen.queryByTestId('stage-control-confirm')).toBeNull();
	});

	it('keeps the Forge row menu within the same boundaries', async () => {
		render(RowMenu, { props: { stage: 'quick_screen' } });
		await fireEvent.click(screen.getByLabelText('Strategy actions'));
		expect(screen.getByText(/Gauntlet/)).toBeTruthy();
		expect(screen.queryByText(/Live/)).toBeNull();
		expect(screen.queryByText(/Paper/)).toBeNull();
	});
});
