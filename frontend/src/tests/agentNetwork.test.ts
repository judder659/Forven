import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentFleet, AgentState, FleetAgent } from '$lib/api/agentsHub';
import AgentNetwork from '$lib/components/agents/AgentNetwork.svelte';
import { networkOrb } from '$lib/components/agents/networkOrb';
import { agentIdentity } from '$lib/utils/agentsHub/identity';

afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

function agent(id: string, name: string, state: AgentState = 'idle'): FleetAgent {
	return {
		id, name, state, enabled: state !== 'paused', pending: state === 'queued' ? 3 : 0,
		running: state === 'running' ? [{ type: 'backtest', title: 'Test BTC' }] : [],
	} as FleetAgent;
}

const fleet = {
	agents: [agent('brain', 'Coordinator'), agent('simulation-agent', 'Simulator', 'running'),
		agent('alpha', 'Custom Alpha', 'queued'), agent('risk-manager', 'Risk', 'paused')],
} as AgentFleet;

describe('Agent network', () => {
	it('renders real activity and opens the correct ID even for renamed and custom nodes', async () => {
		const open = vi.fn();
		const view = render(AgentNetwork, { props: { fleet }, events: { open } });
		expect(view.container).toHaveTextContent('1 working · 2 idle · 1 queued · 1 paused');
		expect(view.getByRole('button', { name: /Risk · Paused/ })).toBeEnabled();
		expect(view.queryByText('Quant Researcher')).toBeNull();
		const running = view.getByRole('button', { name: /Simulator · Working · Validation backtest/ });
		expect(running.title).toContain('Test BTC');
		await fireEvent.click(running);
		await fireEvent.click(view.getByRole('button', { name: /Coordinator/ }));
		await fireEvent.click(view.getByRole('button', { name: /Custom Alpha · 3 queued/ }));
		expect(open.mock.calls.map(([event]) => event.detail)).toEqual(['simulation-agent', 'brain', 'alpha']);
	});

	it('treats the reviewer as a separate role and never infers activity from a past review', async () => {
		const reviewer = vi.fn(), open = vi.fn();
		const view = render(AgentNetwork, { props: { fleet, reviewerState: 'reviewed' }, events: { reviewer, open } });
		expect(view.getByRole('button', { name: /Skeptic · Idle/ })).toBeVisible();
		await view.rerender({ reviewerState: 'reviewing' });
		await fireEvent.click(view.getByRole('button', { name: /Skeptic · Working/ }));
		expect(reviewer).toHaveBeenCalledOnce();
		expect(open).not.toHaveBeenCalled();
		const reviewing = { ...fleet, run_counts: { '@skeptic': { running: 1, blocked: 0, failed: 0 } } };
		await view.rerender({ fleet: reviewing, reviewerState: null });
		expect(view.getByRole('button', { name: /Skeptic · Working/ })).toBeVisible();
		await fireEvent.click(view.getByRole('button', { name: 'List' }));
		expect(view.container.querySelector('canvas')).toBeNull();
		await fireEvent.click(view.getByRole('button', { name: /Skeptic/ }));
		expect(reviewer).toHaveBeenCalledTimes(2);
		await fireEvent.click(view.getByRole('button', { name: 'Map' }));
		expect(view.container.querySelector('canvas')).toBeInTheDocument();
	});

	it('handles missing Brain, empty rosters, large teams and old roster links', async () => {
		const many = Array.from({ length: 12 }, (_, i) => agent('a' + i, 'Custom ' + i));
		const view = render(AgentNetwork, { props: { fleet: { ...fleet, agents: many }, initialView: 'list' } });
		expect(view.getByRole('button', { name: 'List' })).toHaveAttribute('aria-pressed', 'true');
		await fireEvent.click(view.getByRole('button', { name: 'Map' }));
		expect(view.getByRole('button', { name: /Brain/ })).toBeDisabled();
		expect(view.getByRole('button', { name: /View 3 more in list/ })).toBeVisible();
		await view.rerender({ fleet: { ...fleet, agents: [] } });
		expect(view.getByText('No agents in this roster.')).toBeVisible();
		expect(view.container.querySelector('canvas')).toBeNull();
		expect(agentIdentity('constructor')).toEqual(agentIdentity('alpha'));
	});
});

it('keeps the orb static on reduced motion and stops drawing offscreen and on teardown', () => {
	let intersect!: (entries: { isIntersecting: boolean }[]) => void;
	const disconnect = vi.fn();
	vi.stubGlobal('IntersectionObserver', class {
		constructor(callback: typeof intersect) { intersect = callback; }
		observe() {}
		disconnect = disconnect;
	});
	const media = Object.assign(new EventTarget(), { matches: true });
	vi.stubGlobal('matchMedia', () => media);
	vi.stubGlobal('CanvasRenderingContext2D', class {});
	const schedule = vi.fn(() => 17), cancel = vi.fn();
	vi.stubGlobal('requestAnimationFrame', schedule);
	vi.stubGlobal('cancelAnimationFrame', cancel);
	const clearRect = vi.fn(), noop = () => undefined;
	const ctx = {
		clearRect, save: noop, restore: noop, translate: noop, scale: noop, rotate: noop,
		createRadialGradient: () => ({ addColorStop: noop }), fillRect: noop, beginPath: noop,
		arc: noop, fill: noop, stroke: noop, moveTo: noop, lineTo: noop,
	};
	const canvas = { clientWidth: 90, getContext: () => ctx } as unknown as HTMLCanvasElement;
	const action = networkOrb(canvas);
	expect(clearRect).not.toHaveBeenCalled();
	intersect([{ isIntersecting: true }]);
	expect(clearRect).toHaveBeenCalledOnce();
	expect(schedule).not.toHaveBeenCalled();
	media.matches = false;
	media.dispatchEvent(new Event('change'));
	expect(schedule).toHaveBeenCalledOnce();
	intersect([{ isIntersecting: false }]);
	expect(cancel).toHaveBeenCalledWith(17);
	intersect([{ isIntersecting: true }]);
	action?.destroy();
	expect(disconnect).toHaveBeenCalledOnce();
	media.dispatchEvent(new Event('change'));
	expect(schedule).toHaveBeenCalledTimes(2);
});
