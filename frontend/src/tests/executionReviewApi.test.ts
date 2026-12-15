import { expect, it, vi } from 'vitest';
import { acceptExecutionBacktest, restoreValidatedParams } from '../lib/api/executionCheck';

const fetchApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', () => ({ fetchApi }));

it('sends the displayed review identity only in the matching request body', async () => {
	const id = 'f'.repeat(64);
	await acceptExecutionBacktest('s/x', 'run', 'my reason', id);
	await restoreValidatedParams('s/x', 'undo', id);
	expect(fetchApi.mock.calls.map(([path, init]) => [path, init.method, JSON.parse(init.body)])).toEqual([
		['/strategies/s%2Fx/execution-check/accept', 'POST', { result_id: 'run', reason: 'my reason', review_id: id }],
		['/strategies/s%2Fx/execution-check/restore', 'POST', { reason: 'undo', review_id: id }],
	]);
});
