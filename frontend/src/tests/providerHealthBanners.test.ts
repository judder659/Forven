import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import AgentProviderBanner from '$lib/components/AgentProviderBanner.svelte';
import ConnectionHealthBanner from '$lib/components/ConnectionHealthBanner.svelte';

const api = vi.hoisted(() => ({ health: vi.fn() }));
vi.mock('$lib/api', () => ({ getAgentProviderHealth: api.health }));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

beforeEach(() => {
	vi.useFakeTimers();
	api.health.mockReset();
	sessionStorage.clear();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

it('retains a confirmed provider outage across a partial poll, then clears on verified reconnect', async () => {
	const outage = { provider: 'example', state: 'down', kind: 'auth', message: 'Provider authentication failed' };
	api.health.mockResolvedValueOnce({ runtime: [outage] })
		.mockResolvedValueOnce({ warnings: [] })
		.mockResolvedValueOnce({ runtime: [] });
	render(ConnectionHealthBanner);
	await vi.advanceTimersByTimeAsync(0);
	expect(screen.getByRole('alert')).toHaveTextContent('Provider authentication failed');
	await vi.advanceTimersByTimeAsync(30_000);
	expect(screen.getByRole('alert')).toHaveTextContent('Provider authentication failed');
	window.dispatchEvent(new Event('forven:reconnected'));
	await vi.advanceTimersByTimeAsync(1300);
	expect(screen.queryByRole('alert')).toBeNull();
});

it('does not overlap provider reads when a reconnect occurs during a slow poll', async () => {
	let finish!: () => void;
	api.health.mockReturnValueOnce(new Promise(resolve => {
		finish = () => resolve({ warnings: [{ agent_id: 'brain', provider: 'example' }] });
	})).mockResolvedValueOnce({ warnings: [] });
	render(AgentProviderBanner);
	window.dispatchEvent(new Event('forven:reconnected'));
	await vi.advanceTimersByTimeAsync(1300);
	expect(api.health).toHaveBeenCalledOnce();
	finish();
	await vi.advanceTimersByTimeAsync(0);
	expect(screen.getByText(/Affected agents/i)).toBeVisible();
	await vi.advanceTimersByTimeAsync(1300);
	expect(api.health).toHaveBeenCalledTimes(2);
	expect(screen.queryByText(/Affected agents/i)).toBeNull();
});
