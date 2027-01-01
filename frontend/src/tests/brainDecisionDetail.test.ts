import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import BrainDecisionDetailDrawer from '$lib/components/brain/BrainDecisionDetailDrawer.svelte';
import { decisionEvidence } from '$lib/components/brain/decisionEvidence';

const read = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/brain', () => ({ getBrainDecision: read }));

afterEach(() => { cleanup(); read.mockReset(); });

it('shows the worker response and tool results separately from the outcome and linked tasks', async () => {
	const close = vi.fn();
	read.mockResolvedValue({
		id: 42, cycle_id: 'B1234', created_at: '2026-12-01 12:00:00', outcome_display: 'pending',
		decision: { source: 'scheduler' }, situation_summary: 'Review yesterday’s jobs.',
		action_taken: JSON.stringify({
			tool_calls: [{ tool: 'inspect', summary: 'Two candidates' }], response: 'Assigned the follow-up.'
		}),
		linked_tasks: [{ id: 7, agent_id: 'quant-researcher', title: 'Compare controls', status: 'running', strategy_id: 'S123' }]
	});
	render(BrainDecisionDetailDrawer, { decisionId: 42, onClose: close });
	const summary = within(await screen.findByRole('region', { name: 'Decision summary' }));
	expect(summary.getByText('Assigned the follow-up.')).toBeVisible();
	expect(summary.getByText('Pending')).toBeVisible();
	await fireEvent.click(summary.getByText('What prompted this cycle?'));
	expect(summary.getByText('Review yesterday’s jobs.')).toBeVisible();
	await fireEvent.click(screen.getByRole('button', { name: /Tools/ }));
	const evidence = screen.getByRole('region', { name: 'Actions taken' });
	expect(evidence).toHaveFocus();
	expect(within(evidence).getByText('Two candidates')).toBeVisible();
	expect(screen.getByRole('link', { name: 'T00007' })).toHaveAttribute('href', '/tasks/T00007?returnTo=%2Fbrain%3Ftab%3Ddecisions%26d_id%3D42');
	expect(screen.getByRole('link', { name: 'S123' })).toHaveAttribute('href', '/lab/strategy/S123');
	await fireEvent.keyDown(document, { key: 'Escape' });
	expect(close).toHaveBeenCalledOnce();
});

it('keeps legacy action results distinct and leaves broken or truncated JSON in the record', () => {
	const results = decisionEvidence('[{"action":"assign_task","error":"No agent"}]');
	expect(results.toolCalls).toBe(false);
	expect(results.actions[0]).toMatchObject({ name: 'assign_task', summary: 'No agent' });
	expect(decisionEvidence('{"tool_calls":[{"tool": "inspect"…[truncated]')).toEqual({
		response: '', actions: [], toolCalls: false
	});
});

it('rejects mismatched responses and resets long text and evidence when the selected decision changes', async () => {
	const first = { id: 7, linked_tasks: [], action_taken: JSON.stringify({ response: 'A'.repeat(800) }) };
	read.mockResolvedValue(first);
	const view = render(BrainDecisionDetailDrawer, { decisionId: 7, onClose: vi.fn() });
	await fireEvent.click(await screen.findByRole('button', { name: 'Read more' }));
	expect(screen.getByText('A'.repeat(800))).toBeVisible();
	await view.rerender({ decisionId: 8 });
	expect(await screen.findByRole('alert')).toHaveTextContent('Decision record unavailable');
	expect(screen.queryByText('A'.repeat(800))).toBeNull();
	read.mockResolvedValue({ ...first, id: 8 });
	await fireEvent.click(screen.getByText('Retry'));
	expect(await screen.findByRole('button', { name: 'Read more' })).toHaveAttribute('aria-expanded', 'false');
});
