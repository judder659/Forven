import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import Toolsets from '../routes/agents/toolsets/+page.svelte';

const api = vi.hoisted(() => ({
	getForvenAgents: vi.fn(),
	getAgentToolsets: vi.fn(),
	deleteAgentToolsetOverrides: vi.fn(),
}));
vi.mock('$lib/api/forven', () => api);
vi.mock('$app/stores', async () => {
	const { readable } = await import('svelte/store');
	return { page: readable({ url: new URL('http://localhost/agents/toolsets?agent=brain') }) };
});

const source = (names: string[]) => ({
	agent_id: 'brain', all_tools: [],
	contexts: Object.fromEntries(names.map(context => [context, { effective: [], overrides: [
		{ tool_name: 'lookup', enabled: true },
	] }])),
});

afterEach(() => {
	cleanup();
	vi.resetAllMocks();
});

it('reloads remaining exceptions after a partial removal and retries only those exceptions', async () => {
	api.getForvenAgents.mockResolvedValue([{ id: 'brain', name: 'Brain' }]);
	api.getAgentToolsets.mockResolvedValueOnce(source(['research', 'interactive']))
		.mockResolvedValueOnce(source(['interactive'])).mockResolvedValueOnce(source([]));
	api.deleteAgentToolsetOverrides.mockResolvedValueOnce({ deleted: 1 })
		.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValueOnce({ deleted: 1 });
	render(Toolsets);
	await fireEvent.click(await screen.findByRole('button', { name: 'Remove exceptions' }));
	expect(await screen.findByRole('alert')).toHaveTextContent('Connection lost');
	expect(await screen.findByText(/This agent has 1 saved exception/)).toBeInTheDocument();
	await fireEvent.click(screen.getByRole('button', { name: 'Remove exceptions' }));
	expect(await screen.findByText('Removed 1 saved exception.')).toBeInTheDocument();
	expect(api.deleteAgentToolsetOverrides.mock.calls).toEqual([
		['brain', 'research'], ['brain', 'interactive'], ['brain', 'interactive'],
	]);
});
