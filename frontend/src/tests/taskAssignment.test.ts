import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { TaskContainer } from '$lib/api/lifecycle';
import TaskAssignment from '$lib/components/tasks/TaskAssignment.svelte';
import { taskAssignment } from '$lib/components/tasks/taskAssignment';

afterEach(cleanup);
const task: TaskContainer = {
	id: 81, display_id: 'T00081', title: 'Create a strategy from a new idea', status: 'running',
	agent_id: 'strategy-developer', strategy_id: '', audit_log: [], type: 'generate_strategies',
	description: 'Build a strategy.\n\nResearch question\nDevelop an original mechanism around this question. When does demand weaken? Compare equal moves. Use only locally observable inputs.\n\nAdditional instructions.',
	input_data: {
		target_symbol: 'AVAX/USDT', target_timeframe: '4h',
		discovery: { kind: 'explore', comparison_market: 'NEAR/USDT' },
		portfolio_coverage: { live_count: 37, underrepresented_coins: ['AVAX', 'TRX'], direction_priority: null, long_trade_share: null },
	},
};

describe('Task assignment', () => {
	it('extracts the actual research question and keeps the original brief intact', async () => {
		const view = render(TaskAssignment, { props: { task } });
		expect(screen.getByText('When does demand weaken?')).toBeVisible();
		expect(screen.getByText('Compare equal moves.')).toBeVisible();
		for (const field of ['AVAX/USDT', 'NEAR/USDT', '4h', '37 live strategies', 'AVAX']) {
			expect(view.getByTestId('task-assignment')).toHaveTextContent(field);
		}
		expect(screen.queryByText(/Closed trades/)).toBeNull();
		const original = view.container.querySelector('details')!;
		expect(original.open).toBe(false);
		await fireEvent.click(screen.getByText('Original instructions'));
		expect(original.open).toBe(true);
		expect(original.querySelector('div')?.textContent).toBe(task.description);
	});

	it('separates an assigned challenge from training statistics and retains a measured zero', () => {
		const result = taskAssignment({
			...task,
			description: 'Rules.\n\nResearch question\nTest unusually high turnover. This was selected from 48 comparisons.',
			input_data: {
				discovery: { kind: 'challenge', timeframe: '1h' },
				portfolio_coverage: { long_trade_share: 0, direction_priority: 'long_deficit' },
			},
		});
		expect(result.objective).toBe('Test unusually high turnover.');
		expect(result.facts).toEqual([{ label: 'Timeframe', value: '1h' }]);
		expect(result.coverage?.long).toBe(0);
	});

	it('never extracts example parameters from instructions or fabricates missing task inputs', () => {
		const result = taskAssignment({ ...task, description: 'Choose a timeframe (e.g. 4h).', input_data: null });
		expect(result.facts).toEqual([]);
		expect(result.coverage).toBeNull();
		expect(taskAssignment({ ...task, type: 'other', description: '', input_data: { prompt: 'Review this run.' } }).objective).toBe('Review this run.');
	});
});
