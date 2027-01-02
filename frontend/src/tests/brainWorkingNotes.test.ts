import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/core';
import BrainMemoryTab from '$lib/components/brain/BrainMemoryTab.svelte';

const api = vi.hoisted(() => ({
	getBrainMemory: vi.fn(), getBrainMemoryHistory: vi.fn(), putBrainMemory: vi.fn(),
}));
vi.mock('$lib/api/brain', () => api);
vi.mock('$app/navigation', () => ({ beforeNavigate: vi.fn() }));

const notes = { body: 'Watch [BTC]. Then [btc].', char_count: 24, cap: 2000, revision: 'v1', updated_by: 'brain' };

beforeEach(() => {
	vi.resetAllMocks();
	api.getBrainMemory.mockResolvedValue(notes);
	api.getBrainMemoryHistory.mockResolvedValue({ history: [
		{ id: 3, mutation_type: 'replace', before_excerpt: 'Compare [BTC].', after_excerpt: 'Updated watchlist', mutated_by: 'operator' },
		{ id: 2, mutation_type: 'add', before_excerpt: '', after_excerpt: 'AVAX', mutated_by: 'brain' },
	] });
});

afterEach(cleanup);

it('highlights literal case-insensitive matches and finds prior text inside a change', async () => {
	render(BrainMemoryTab);
	const find = await screen.findByRole('searchbox', { name: 'Search notes and changes' });
	await fireEvent.input(find, { target: { value: '[btc].' } });
	const body = screen.getByTestId('current-notes');
	expect(body.textContent).toBe(notes.body);
	expect(body.querySelectorAll('mark')).toHaveLength(2);
	const changes = within(screen.getByRole('region', { name: 'Recent changes' }));
	expect(changes.getAllByRole('listitem')).toHaveLength(1);
	expect(changes.getByText(/operator/)).toBeVisible();
	await fireEvent.input(find, { target: { value: 'missing' } });
	await fireEvent.click(changes.getByRole('button', { name: 'Clear search' }));
	expect(changes.getAllByRole('listitem')).toHaveLength(2);
	expect(api.putBrainMemory).not.toHaveBeenCalled();
});

it('counts code points, blocks over-cap drafts and can cancel the confirmation with Escape', async () => {
	api.getBrainMemory.mockResolvedValue({ ...notes, body: 'a', char_count: 1, cap: 2 });
	render(BrainMemoryTab);
	await fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
	const draft = screen.getByRole('textbox', { name: 'Working notes draft' });
	const save = screen.getByRole('button', { name: 'Save' });
	await fireEvent.input(draft, { target: { value: '🧪23' } });
	expect(save).toBeDisabled();
	expect(screen.getByRole('alert')).toHaveTextContent('Remove 1 more character');
	await fireEvent.input(draft, { target: { value: '🧪2' } });
	expect(save).toBeEnabled();
	await fireEvent.click(save);
	await fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
	expect(screen.queryByRole('dialog')).toBeNull();
	expect(draft).toHaveValue('🧪2');
	expect(api.putBrainMemory).not.toHaveBeenCalled();
});

it('hides cached notes and history if access is withdrawn', async () => {
	render(BrainMemoryTab);
	await screen.findByTestId('current-notes');
	api.getBrainMemory.mockRejectedValueOnce(new ApiError(403, 'private'));
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	expect(await screen.findByRole('alert')).toHaveTextContent('Sign in');
	expect(screen.queryByTestId('current-notes')).toBeNull();
	expect(screen.queryByRole('region', { name: 'Recent changes' })).toBeNull();
	expect(screen.queryByText('private')).toBeNull();
});
