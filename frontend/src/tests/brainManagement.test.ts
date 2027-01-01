import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const api = vi.hoisted(() => ({
	getBrainMemory: vi.fn(),
	getBrainMemoryHistory: vi.fn(),
	putBrainMemory: vi.fn(),
	getBrainOverview: vi.fn(),
	getBrainDecisions: vi.fn(),
	getBrainDecision: vi.fn(),
	recallSimilarSituation: vi.fn(),
	triggerBrainCycle: vi.fn(),
}));
const navigation = vi.hoisted(() => ({ beforeNavigate: vi.fn(), goto: vi.fn() }));
vi.mock('$lib/api/brain', () => api);
vi.mock('$app/navigation', () => navigation);
vi.mock('$app/stores', () => ({
	page: {
		subscribe(update: (state: { url: URL }) => void) {
			update({ url: new URL('http://localhost/brain?tab=decisions&d_strategy=S123') });
			return () => {};
		},
	},
}));

import BrainMemoryTab from '$lib/components/brain/BrainMemoryTab.svelte';
import BrainOverviewTab from '$lib/components/brain/BrainOverviewTab.svelte';
import BrainDecisionsTab from '$lib/components/brain/BrainDecisionsTab.svelte';

let target: HTMLElement;
let app: ReturnType<typeof mount> | null;
const notes = { body: 'old notes', updated_at: '2026-01-01', updated_by: 'brain', char_count: 9, cap: 2000, revision: 'v1' };

async function settle() {
	for (let i = 0; i < 10; i++) await tick();
}

function button(text: string): HTMLButtonElement {
	const b = [...target.querySelectorAll('button')].find((el) => el.textContent?.trim().startsWith(text));
	if (!b) throw new Error('Missing button ' + text);
	return b;
}

function edit(field: HTMLInputElement | HTMLTextAreaElement, body: string) {
	field.value = body;
	field.dispatchEvent(new Event('input', { bubbles: true }));
}

beforeEach(() => {
	for (const mock of Object.values(api)) mock.mockReset();
	navigation.beforeNavigate.mockReset();
	target = document.createElement('div');
	document.body.appendChild(target);
	vi.useFakeTimers();
	api.getBrainMemory.mockResolvedValue(notes);
	api.getBrainMemoryHistory.mockResolvedValue({ history: [] });
});

afterEach(async () => {
	if (app) await unmount(app);
	app = null;
	target.remove();
	vi.restoreAllMocks();
	vi.useRealTimers();
});

describe('Brain management', () => {
	it('keeps an unsaved draft, shows intervening notes, and asks before leaving', async () => {
		app = mount(BrainMemoryTab, { target });
		await settle();
		button('Edit').click();
		await settle();
		const field = target.querySelector('textarea')!;
		edit(field, 'draft');
		await settle();
		const cancel = vi.fn();
		vi.spyOn(window, 'confirm').mockReturnValue(false);
		navigation.beforeNavigate.mock.calls[0][0]({ cancel });
		expect(cancel).toHaveBeenCalledOnce();
		api.getBrainMemory.mockResolvedValue({ ...notes, body: 'update from another cycle', revision: 'v2' });
		await vi.advanceTimersByTimeAsync(30_000);
		await settle();
		expect(field.value).toBe('draft');
		expect(target.textContent).toContain('update from another cycle');
		expect(button('Save').disabled).toBe(true);
		button('I reviewed').click();
		await settle();
		edit(field, 'merged');
		await settle();
		button('Save').click();
		await settle();
		api.putBrainMemory.mockResolvedValue({ ...notes, body: 'merged', revision: 'v3' });
		api.getBrainMemory.mockResolvedValue({ ...notes, body: 'merged', revision: 'v3' });
		api.getBrainMemoryHistory.mockRejectedValueOnce(new Error('Offline'));
		button('Confirm').click();
		await settle();
		expect(api.putBrainMemory).toHaveBeenCalledExactlyOnceWith('merged', { expectedRevision: 'v2' });
		expect(target.textContent).toContain('Working notes saved');
		expect(target.textContent).toContain('Change history is unavailable');
		expect(target.textContent).not.toContain('Could not save');
	});

	it('refuses a stale save after confirmation without discarding the draft', async () => {
		app = mount(BrainMemoryTab, { target });
		await settle();
		button('Edit').click();
		await settle();
		const field = target.querySelector('textarea')!;
		edit(field, 'draft');
		await settle();
		button('Save').click();
		await settle();
		api.putBrainMemory.mockRejectedValue(new Error('Working notes changed'));
		api.getBrainMemory.mockResolvedValue({ ...notes, body: 'latest', revision: 'v2' });
		button('Confirm').click();
		await settle();
		expect(field.value).toBe('draft');
		expect(target.textContent).toContain('latest');
		expect(button('Save').disabled).toBe(true);
	});

	it('labels cached state after a poll failure and clears it after a successful retry', async () => {
		api.getBrainOverview.mockResolvedValue({
			memory: notes, stats: {}, attention: [], active_tasks: [], activity: [], repeated_failures: [], recent_tasks: [],
		});
		app = mount(BrainOverviewTab, { target });
		await settle();
		api.getBrainOverview.mockRejectedValueOnce(new Error('offline'));
		await vi.advanceTimersByTimeAsync(30_000);
		await settle();
		expect(target.textContent).toContain('Counts may be out of date');
		expect(target.textContent).toContain('old notes');
		button('Retry').click();
		await settle();
		expect(target.textContent).not.toContain('Counts may be out of date');
	});

	it('paginates and retries the applied query even while a different filter is being typed', async () => {
		api.getBrainDecisions.mockResolvedValueOnce({ items: [{ id: 1, cycle_id: 'c-1' }], total: 2 })
			.mockRejectedValueOnce(new Error('offline'))
			.mockResolvedValueOnce({ items: [{ id: 2, cycle_id: 'c-2' }], total: 2 });
		app = mount(BrainDecisionsTab, { target });
		await settle();
		edit(target.querySelector('input[placeholder="e.g. S00123"]')!, 'S999');
		await settle();
		button('Load more').click();
		await settle();
		expect(target.textContent).toContain('offline');
		button('Retry').click();
		await settle();
		expect(api.getBrainDecisions).toHaveBeenLastCalledWith({ strategyId: 'S123', offset: 1, limit: 50 });
		expect(target.textContent).toContain('2 of 2 decisions');
		expect(target.textContent).not.toContain('offline');
	});

	it('only restores complete excerpts, with the reviewed revision', async () => {
		api.getBrainMemoryHistory.mockResolvedValue({ history: [
			{ id: 1, before_excerpt: 'earlier', mutation_type: 'replace' },
			{ id: 2, before_excerpt: '…partial', mutation_type: 'replace' },
			{ id: 3, before_excerpt: 'x'.repeat(200), mutation_type: 'replace' },
		] });
		app = mount(BrainMemoryTab, { target });
		await settle();
		expect([...target.querySelectorAll('button')].filter(b => b.textContent?.includes('Revert to before'))).toHaveLength(1);
		button('Revert to before').click();
		await settle();
		expect(api.putBrainMemory).not.toHaveBeenCalled();
		api.putBrainMemory.mockResolvedValue({ ...notes, body: 'earlier', revision: 'v2' });
		button('Confirm').click();
		await settle();
		expect(api.putBrainMemory).toHaveBeenCalledExactlyOnceWith('earlier', { expectedRevision: 'v1' });
	});

	it('refuses a clear when a new cycle arrives during confirmation', async () => {
		app = mount(BrainMemoryTab, { target });
		await settle();
		button('Clear notes').click();
		await settle();
		api.getBrainMemory.mockResolvedValue({ ...notes, body: 'in flight update', revision: 'v2' });
		await vi.advanceTimersByTimeAsync(30_000);
		await settle();
		button('Confirm').click();
		await settle();
		expect(api.putBrainMemory).not.toHaveBeenCalled();
		expect(target.textContent).toContain('in flight update');
		expect(target.textContent).toContain('notes changed during confirmation');
	});

	it('builds a local task link for recall results and combines time and outcome filters', async () => {
		api.getBrainDecisions.mockResolvedValue({ items: [], total: 0 });
		api.recallSimilarSituation.mockResolvedValue({ ok: true, hits: [
			{ id: 7, source: 'agent_tasks', score: 1, deep_link_url: 'https://invalid.example/not-local' },
		] });
		app = mount(BrainDecisionsTab, { target });
		await settle();
		button('Timed out').click();
		await settle();
		button('Last 24h').click();
		await settle();
		expect(api.getBrainDecisions).toHaveBeenLastCalledWith({
			strategyId: 'S123', outcome: 'timed_out', hours: 24, offset: 0, limit: 50,
		});
		edit(target.querySelector('input[type=search]')!, 'missing labels');
		await settle();
		button('Recall').click();
		await settle();
		button('Task #7').click();
		expect(navigation.goto).toHaveBeenLastCalledWith('/tasks/T00007?returnTo=%2Fbrain');
	});

	it('filters by the linked research execution status without equating completion to success', async () => {
		api.getBrainDecisions.mockResolvedValue({ items: [{ id: 12, cycle_id: 'research-' + 'f'.repeat(32),
			outcome_display: 'completed', outcome_observed: null }], total: 1 });
		app = mount(BrainDecisionsTab, { target });
		await settle();
		const select = target.querySelector('optgroup[label="Research status"]')!.closest('select')!;
		select.value = 'completed';
		select.dispatchEvent(new Event('change', { bubbles: true }));
		await settle();
		expect(api.getBrainDecisions).toHaveBeenLastCalledWith({
			strategyId: 'S123', outcome: 'completed', offset: 0, limit: 50,
		});
		expect(button('research-').textContent).toContain('completed');
		expect(button('research-').textContent).not.toContain('success');
	});

	it('blocks cycle requests after a stale refresh or disabled agent', async () => {
		api.getBrainOverview.mockResolvedValue({
			memory: notes, stats: {}, attention: [], active_tasks: [], activity: [], repeated_failures: [], recent_tasks: [],
			status: { enabled: true, schedules: [] },
		});
		app = mount(BrainOverviewTab, { target });
		await settle();
		expect(button('Run cycle now').disabled).toBe(false);
		api.getBrainOverview.mockRejectedValueOnce(new Error('offline'));
		await vi.advanceTimersByTimeAsync(30_000);
		await settle();
		expect(button('Run cycle now').disabled).toBe(true);
		expect(button('Pause Brain agent').disabled).toBe(true);
		api.getBrainOverview.mockResolvedValue({
			memory: notes, stats: {}, attention: [], active_tasks: [], activity: [], repeated_failures: [], recent_tasks: [],
			status: { enabled: false, schedules: [] },
		});
		button('Retry').click();
		await settle();
		expect(button('Run cycle now').disabled).toBe(true);
		expect(api.triggerBrainCycle).not.toHaveBeenCalled();
	});
});
