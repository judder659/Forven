import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { TaskTranscriptMessage } from '$lib/api';
import TaskTrace from '$lib/components/tasks/TaskTrace.svelte';

afterEach(cleanup);

const message: TaskTranscriptMessage = {
	id: 1, seq: 0, role: 'assistant', task_display_id: 'T00012', agent_id: 'quant-researcher',
	content: 'Verify the receipts.', reasoning: 'Check with the reference.', tool_round: 0,
	tool_args: null, tool_call_id: null, tool_name: null, tool_result: null,
	provider: 'test', model_id: 'example', input_tokens: 0, output_tokens: 47, created_at: '2026-12-01 15:05:10',
};

const props = {
	tab: 'tools',
	toolCalls: [
		{ id: 1, tool_name: 'inspect', input_json: '{"symbol":"BTC"}', output_summary: 'ok', duration_ms: 0 },
		{ id: 2, tool_name: 'read', input_json: 'data', output_summary: '{"ok": false, "error":"Missing history"}' },
		{ id: 3, tool_name: 'inspect', error: 'Permission denied' },
	],
	transcript: [message, { ...message, id: 2, role: 'tool', reasoning: null, content: null,
		tool_name: 'read', tool_result: 'Error: no rows', tool_args: '{"limit":20}' }],
	auditLog: [{ event: 'task_started', from: 'queued', to: 'running', reason: 'Slot available', metadata: { attempts: 0 } }],
};

describe('Task trace', () => {
	it('deep links, finds tool errors and keeps original numbering and the user’s choice on refresh', async () => {
		const view = render(TaskTrace, { props: { ...props, initialToolIndex: 1 } });
		const step = () => view.getByTestId('trace-step-2');
		await view.findByRole('heading', { name: 'Output' });
		expect(step()).toHaveAttribute('aria-expanded', 'true');
		expect(view.getByTestId('trace-step-1')).toHaveTextContent('0ms');
		await fireEvent.click(step());
		await view.rerender({ toolCalls: props.toolCalls.slice() });
		expect(step()).toHaveAttribute('aria-expanded', 'false');
		await fireEvent.click(view.getByRole('button', { name: 'Errors (2)' }));
		expect(view.queryByTestId('trace-step-1')).toBeNull();
		expect(step()).toHaveTextContent('Missing history');
		await fireEvent.input(view.getByRole('searchbox'), { target: { value: 'permission' } });
		expect(view.getByTestId('trace-step-3')).toHaveTextContent('Permission denied');
		expect(view.queryByTestId('trace-step-2')).toBeNull();
	});

	it('keeps round and token metadata and locates text inside collapsed fields', async () => {
		const view = render(TaskTrace, { props: { ...props, tab: 'transcript' } });
		expect(view.getByTestId('trace-step-1')).toHaveTextContent('Round 1 · test / example · 0 in · 47 out');
		expect(view.getByTestId('trace-step-1')).toHaveTextContent('2026-12-01 15:05:10 UTC');
		await fireEvent.input(view.getByRole('searchbox'), { target: { value: 'reference' } });
		expect(view.queryByTestId('trace-step-2')).toBeNull();
		await fireEvent.click(view.getByTestId('trace-step-1'));
		expect(view.getByText('Check with the reference.')).toBeVisible();
		await view.rerender({ tab: 'audit' });
		expect(view.getByRole('searchbox')).toHaveValue('');
		expect(view.getByTestId('trace-step-1')).toHaveTextContent('queued → running');
		await fireEvent.click(view.getByRole('button', { name: 'Expand all' }));
		await fireEvent.click(view.getByText('Event details'));
		expect(view.getByText(/"attempts": 0/)).toBeVisible();
	});
});
