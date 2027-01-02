import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import Integrations from '../routes/integrations/+page.svelte';
import Servers from '../routes/integrations/mcp/+page.svelte';

const dropzone = vi.hoisted(() => ({
	getAiDropzoneContext: vi.fn(), getAiDropzoneSession: vi.fn(), listAiDropzoneSessions: vi.fn(),
	getRecentIntake: vi.fn(), getBacktestingRuns: vi.fn(), checkHealth: vi.fn(),
}));
const mcp = vi.hoisted(() => ({
	listMCPServers: vi.fn(), createMCPServer: vi.fn(), deleteMCPServer: vi.fn(), testMCPServer: vi.fn(),
}));
vi.mock('$lib/api', () => dropzone);
vi.mock('$lib/api/mcp', () => mcp);
vi.mock('$app/navigation', () => ({ beforeNavigate: vi.fn() }));

beforeEach(() => {
	vi.resetAllMocks();
	dropzone.getAiDropzoneContext.mockResolvedValue(null);
	dropzone.getRecentIntake.mockResolvedValue(null);
	dropzone.getBacktestingRuns.mockResolvedValue({ runs: [] });
	dropzone.checkHealth.mockResolvedValue({ status: 'ok' });
});
afterEach(() => {
	cleanup();
	localStorage.clear();
});

it('retains a working Drop Zone session outside the recent-session page', async () => {
	const key = 'forven:ai-dropzone:active-session-id';
	localStorage.setItem(key, 'ADZ-1');
	dropzone.listAiDropzoneSessions.mockResolvedValue({ sessions: [] });
	dropzone.getAiDropzoneSession.mockResolvedValue({
		id: 'ADZ-1', label: 'Ongoing work', objective: 'Keep this research attached', status: 'active', strategies: [], runs: [],
	});
	render(Integrations);
	expect(await screen.findByText(/Keep this research attached/)).toBeVisible();
	expect(screen.getByRole('combobox', { name: 'Session' })).toHaveValue('ADZ-1');
	expect(screen.getByRole('button', { name: 'Close' })).toBeEnabled();
	expect(localStorage.getItem(key)).toBe('ADZ-1');
	expect(dropzone.getAiDropzoneSession).toHaveBeenCalledExactlyOnceWith('ADZ-1');
});

it('requires a fresh MCP delete review if an intervening list refresh changes the server', async () => {
	const existing = { name: 'existing', transport: 'stdio', enabled: false, updated_at: 'first' };
	mcp.listMCPServers.mockResolvedValueOnce({ servers: [existing] }).mockResolvedValue({
		servers: [{ ...existing, updated_at: 'new revision' }],
	});
	let finish!: () => void;
	mcp.createMCPServer.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
	render(Servers);
	await fireEvent.click(await screen.findByRole('button', { name: '+ Add Server' }));
	await fireEvent.input(screen.getByLabelText('Name', { exact: true }), { target: { value: 'new-server' } });
	await fireEvent.input(screen.getByLabelText('Command', { exact: true }), { target: { value: 'local-fixture' } });
	await fireEvent.click(screen.getByRole('checkbox', { name: /Enabled/ }));
	await fireEvent.click(screen.getByRole('button', { name: 'Create' }));
	await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
	const dialog = screen.getByRole('dialog');
	finish();
	await screen.findByRole('button', { name: '+ Add Server' });
	await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
	expect(await screen.findByText(/changed since you opened this confirmation/)).toBeVisible();
	expect(mcp.deleteMCPServer).not.toHaveBeenCalled();
});
