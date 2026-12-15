import { describe, expect, it } from 'vitest';
import { localReturnPath, recallTarget, taskHref } from '$lib/utils/navigationLinks';

const page = new URL('http://localhost:8003/tasks/T00001');
const fallback = '/agents?tab=tasks';

describe('Recall links and task navigation', () => {
	it('maps stable row links to the exact decision drawer and display-ID run', () => {
		expect(recallTarget('decisions', '27')).toBe('/brain?tab=decisions&d_id=27');
		expect(recallTarget('tasks', '8')).toBe('/tasks/T00008?returnTo=%2Fbrain');
		expect(recallTarget('tasks', '987654')).toBe('/tasks/T987654?returnTo=%2Fbrain');
		expect(taskHref({ id: 3, display_id: 'AT20001' }, '/agents')).toBe('/tasks/AT20001?returnTo=%2Fagents');
		expect(recallTarget('unknown', '27')).toBeNull();
	});
	it.each(['0', '01', '../1', '1x', '-1', '0008', '9007199254740993', '1%2f2'])('refuses ambiguous row ID %s', (id) => {
		expect(recallTarget('tasks', id)).toBeNull();
		expect(recallTarget('decisions', id)).toBeNull();
	});
	it.each(['//example.invalid', '/\\example.invalid', 'about:blank', '/api/health', '/_app/foo', '/ws/live', '/%252fexample.invalid', 'https://localhost:8003/tasks'])('goes back to Runs for %s', (value) => {
		expect(localReturnPath(value, page, fallback)).toBe(fallback);
	});
	it('round-trips filters, fragments and the active decision drawer', () => {
		const from = '/brain?tab=decisions&d_id=8&d_strategy=BTC%2FUSDT#recent';
		const next = new URL(taskHref({ id: 4 }, from), page);
		expect(localReturnPath(next.searchParams.get('returnTo'), page, fallback)).toBe(from);
	});
});
