import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import SchedulesView from '$lib/components/agents/SchedulesView.svelte';
import { formatIntervalMs, minutesToMs, msToMinutes } from '$lib/utils/schedule';

const job = (id: string, expression: string) => ({
	id, name: id, enabled: true, command: 'review', schedule_type: 'interval', schedule_expr: expression,
});

afterEach(cleanup);

it('preserves the cadence of existing fractional-minute intervals', async () => {
	expect(minutesToMs(msToMinutes('20000'))).toBe('20000');
	expect(formatIntervalMs('90000')).toBe('every 90s');
	const onSave = vi.fn().mockResolvedValue(undefined);
	render(SchedulesView, { jobs: [job('Review', '90000')], onSave });
	await fireEvent.click(screen.getByTitle('Change the schedule'));
	expect(screen.getByLabelText('Schedule')).toHaveValue('1.5');
	await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
	expect(onSave).toHaveBeenCalledExactlyOnceWith('Review', 'interval', '90000');
});

it('prevents a second edit or toggle while the existing schedule save is pending', async () => {
	let finish!: () => void;
	const onSave = vi.fn().mockReturnValueOnce(new Promise<void>(resolve => { finish = resolve; }));
	render(SchedulesView, { jobs: [job('Review', '60000'), job('Study', '120000')], onSave });
	await fireEvent.click(screen.getAllByTitle('Change the schedule')[0]);
	await fireEvent.input(screen.getByLabelText('Schedule'), { target: { value: '3' } });
	await fireEvent.click(screen.getByRole('button', { name: 'Save' }));

	expect(screen.getByTitle('Change the schedule')).toBeDisabled();
	expect(screen.getByRole('switch', { name: 'Turn off Study' })).toBeDisabled();
	expect(screen.getByLabelText('Schedule')).toHaveValue('3');
	finish();
	await screen.findByRole('button', { name: 'every 1m' });
	expect(screen.getAllByTitle('Change the schedule')).toHaveLength(2);
	expect(onSave).toHaveBeenCalledExactlyOnceWith('Review', 'interval', '180000');
});

it('keeps a draft when a poll observes a newer cadence and refuses to overwrite it', async () => {
	const onSave = vi.fn();
	const view = render(SchedulesView, { jobs: [job('Review', '60000')], onSave });
	await fireEvent.click(screen.getByTitle('Change the schedule'));
	await fireEvent.input(screen.getByLabelText('Schedule'), { target: { value: '6' } });
	await view.rerender({ jobs: [job('Review', '60000')], loading: true, onSave });
	expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
	await view.rerender({ jobs: [job('Review', '120000')], loading: false, onSave });
	await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
	expect(onSave).not.toHaveBeenCalled();
	expect(screen.getByLabelText('Schedule')).toHaveValue('6');
	expect(screen.getByText(/schedule changed while you were editing/i)).toBeVisible();
});

it('surfaces a timed-out job from an upgraded profile under the failing filter', async () => {
	render(SchedulesView, { jobs: [{
		...job('Review', '60000'), last_run_at: new Date().toISOString(),
		last_status: 'timeout', last_error: 'Previous review timed out',
	}], onSave: vi.fn() });
	await fireEvent.click(screen.getByRole('button', { name: 'Failing 1' }));
	expect(screen.getByText('Previous review timed out')).toBeVisible();
	expect(screen.queryByText(/Note from the last run/)).toBeNull();
});
