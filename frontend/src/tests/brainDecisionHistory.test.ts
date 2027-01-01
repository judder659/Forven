import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import BrainDecisionsTab from '$lib/components/brain/BrainDecisionsTab.svelte';

const api = vi.hoisted(() => ({ list: vi.fn(), recall: vi.fn(), goto: vi.fn() }));
const listeners = vi.hoisted(() => new Set<(state: { url: URL }) => void>());
vi.mock('$lib/api/brain', () => ({ getBrainDecisions: api.list, recallSimilarSituation: api.recall, getBrainDecision: vi.fn() }));
vi.mock('$app/navigation', () => ({ goto: api.goto }));
vi.mock('$app/stores', () => ({
	page: {
		subscribe(update: (state: { url: URL }) => void) {
			update({ url: new URL('http://localhost/brain?tab=decisions&d_strategy=S123') });
			listeners.add(update);
			return () => { listeners.delete(update); };
		},
	},
}));

const cycle = {
	id: 42, cycle_id: 'B0042', created_at: '2026-12-01 02:30:00',
	situation_summary: '[scheduler] Review the portfolio', decision: { source: 'scheduler' },
	action_taken: JSON.stringify({ response: 'Queued a comparison', tool_calls: [{ tool: 'compare' }] }),
	outcome_display: 'pending', linked_task_count: 2,
};

afterEach(() => {
	cleanup();
	vi.resetAllMocks();
});

it('shows the saved response, links the exact cycle and keeps unsubmitted filters out of its URL', async () => {
	api.list.mockResolvedValue({ items: [cycle], total: 1 });
	render(BrainDecisionsTab);
	const entry = await screen.findByRole('button', { name: /Queued a comparison/ });
	expect(entry).toHaveTextContent('2 linked tasks · 1 tool call');
	await fireEvent.input(screen.getByLabelText('Strategy ID'), { target: { value: 'S999' } });
	await fireEvent.click(entry);
	expect(api.goto).toHaveBeenCalledWith('/brain?tab=decisions&d_strategy=S123&d_id=42', expect.any(Object));
	expect(api.recall).not.toHaveBeenCalled();
});

it('handles a shifted page boundary and falls back to the situation when the action log is incomplete', async () => {
	api.list.mockResolvedValueOnce({ items: [cycle], total: 2 }).mockResolvedValueOnce({
		items: [cycle, { ...cycle, id: 41, cycle_id: 'B0041', action_taken: '{"response":"interrupted' }], total: 3,
	});
	render(BrainDecisionsTab);
	await fireEvent.click(await screen.findByRole('button', { name: /Load more/ }));
	expect(await screen.findByRole('button', { name: /Review the portfolio/ })).toBeVisible();
	expect(screen.getAllByRole('button', { name: /Queued a comparison/ })).toHaveLength(1);
	expect(screen.queryByText(/interrupted/)).toBeNull();
	expect(screen.queryByRole('button', { name: /Load more/ })).toBeNull();
});

it('refreshes history for a new filtered link on the same tab', async () => {
	api.list.mockResolvedValueOnce({ items: [cycle], total: 1 }).mockResolvedValue({ items: [], total: 0 });
	render(BrainDecisionsTab);
	await screen.findByRole('button', { name: /Queued a comparison/ });
	const url = new URL('http://localhost/brain?tab=decisions&d_outcome=failed');
	listeners.forEach(update => update({ url }));
	expect(await screen.findByText('No decisions match these filters.')).toBeVisible();
	expect(api.list).toHaveBeenLastCalledWith({ limit: 50, offset: 0, outcome: 'failed' });
	expect(api.list).toHaveBeenCalledTimes(2);
});
