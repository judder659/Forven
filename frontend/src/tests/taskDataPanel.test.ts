import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { TaskContainer } from '$lib/api/lifecycle';
import TaskData from '$lib/components/tasks/TaskData.svelte';

const task: TaskContainer = {
	id: 12, display_id: 'T00012', title: 'Recheck', status: 'done',
	agent_id: 'brain', strategy_id: '', audit_log: [], type: 'review',
	input_data: '  {"details":["<i>literal</i>","[redacted]"]}  ',
	output_data: '  {"incomplete":\n', decision: false, retries: 0,
	diagnostic_details: { nested: 'Very specific phrase' }, extra: null,
};
const props = {
	task, transcript: [], auditLog: [{ event: 'end' }], toolCalls: [{ tool: 'read', duration_ms: 0 }],
};

afterEach(cleanup);

describe('Task data', () => {
	it('finds hidden fields by label, raw name and nested value without hiding false, zero or null', async () => {
		render(TaskData, { ...props, tab: 'data' });
		expect(screen.getByText('false')).toBeVisible();
		expect(screen.queryByText('Retries')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: /Show .* more fields/ }));
		expect(screen.getByText('Retries')).toBeVisible();
		expect(screen.getByText('0')).toBeVisible();
		expect(screen.getByText('null')).toBeVisible();
		await fireEvent.click(screen.getByRole('button', { name: /Show fewer fields/ }));
		const search = screen.getByRole('searchbox');
		for (const value of ['diagnostic_details', 'diagnostic details', 'VERY SPECIFIC']) {
			await fireEvent.input(search, { target: { value } });
			expect(screen.getByText('Diagnostic details')).toBeVisible();
			expect(screen.queryByText('Decision')).toBeNull();
		}
		await fireEvent.input(search, { target: { value: 'absent' } });
		expect(screen.getByText('No matching fields.')).toBeVisible();
		await fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
		expect(screen.getByText('Decision')).toBeVisible();
	});

	it('keeps embedded JSON strings and partial results intact and treats recorded markup as text', async () => {
		const { container } = render(TaskData, { ...props, tab: 'data' });
		await fireEvent.click(screen.getByText('Input data'));
		await fireEvent.click(screen.getByText('Original string'));
		const raw = container.querySelector('details details pre');
		expect(raw?.textContent).toBe(task.input_data);
		expect(container.querySelector('i')).toBeNull();
		await fireEvent.click(screen.getByText('Output data'));
		expect(screen.getByText('Output data').closest('details')?.querySelector('pre')?.textContent).toBe(task.output_data);
	});

	it('exposes the selected API record as JSON without changing its contents', async () => {
		const { container } = render(TaskData, { ...props, tab: 'raw' });
		const sources = within(screen.getByRole('group', { name: 'JSON source' }));
		const data = () => JSON.parse(container.querySelector('pre')!.textContent!);
		expect(data()).toEqual(task);
		await fireEvent.click(sources.getByRole('button', { name: /Audit log/ }));
		expect(data()).toEqual(props.auditLog);
		await fireEvent.click(sources.getByRole('button', { name: /Tool calls/ }));
		expect(data()).toEqual(props.toolCalls);
		await fireEvent.click(sources.getByRole('button', { name: /Transcript/ }));
		expect(data()).toEqual([]);
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Wrap lines' }));
		expect(data()).toEqual([]);
	});
});
