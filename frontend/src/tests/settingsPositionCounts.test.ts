import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { updateSettingsSection } from '$lib/api';
import { ApiError } from '$lib/api/core';
import SettingsFieldRow from '$lib/components/settings/primitives/SettingsFieldRow.svelte';
import SettingsSaveBar from '$lib/components/settings/shell/SettingsSaveBar.svelte';
import { clearDirty, dirtyFields, markField, originalValues, pendingValues } from '$lib/settings/dirty';
import { SETTINGS_MANIFEST } from '$lib/settings/manifest';
import { entryValue } from '$lib/settings/values';

vi.mock('$lib/api', () => ({ updateSettingsSection: vi.fn() }));
vi.mock('$lib/stores/processTracker', () => ({ addToast: vi.fn() }));

const update = vi.mocked(updateSettingsSection);
const drawdown = 'risk.max_drawdown_pct';

beforeEach(() => {
	clearDirty();
	originalValues.set({});
	update.mockReset().mockResolvedValue({ status: 'ok' });
});

afterEach(cleanup);

describe.each(['max_concurrent_positions', 'paper_max_concurrent_positions'])('%s', key => {
	const id = `risk.${key}`;
	const field = SETTINGS_MANIFEST.find(entry => entry.id === id)!;

	function renderField(settings: Record<string, unknown> = {}): HTMLInputElement {
		const value = entryValue(settings, field);
		originalValues.set({ [id]: value, [drawdown]: 30 });
		render(SettingsFieldRow, { props: {
			id, label: field.label, description: field.description, type: 'number',
			defaultValue: field.default, value,
		} });
		render(SettingsSaveBar, { props: { currentValues: {} } });
		return document.getElementById(id) as HTMLInputElement;
	}

	it.each([0, 1, 1000])('saves the valid whole count %s unchanged', async count => {
		const input = renderField(field.default === count ? { [key]: 25 } : {});
		expect(input.min).toBe('0');
		expect(input.step).toBe('1');
		expect(input.max).toBe('1000');

		await fireEvent.input(input, { target: { value: String(count) } });
		expect(input.validity.valid).toBe(true);
		await fireEvent.click(screen.getByRole('button', { name: 'Save all' }));
		expect(update).toHaveBeenCalledExactlyOnceWith('risk', { [key]: count });
		await waitFor(() => expect(get(originalValues)[id]).toBe(count));
	});

	it('shows the server refusal for a fraction and retains the exact draft', async () => {
		const input = renderField();
		const detail = `risk.${key} must be a whole number`;
		update.mockRejectedValueOnce(new ApiError(422, detail));

		await fireEvent.input(input, { target: { value: '0.5' } });
		expect(input.validity.stepMismatch).toBe(true);
		await fireEvent.click(screen.getByRole('button', { name: 'Save all' }));
		expect(update).toHaveBeenCalledExactlyOnceWith('risk', { [key]: 0.5 });
		expect(await screen.findByRole('alert')).toHaveTextContent(detail);
		expect(get(dirtyFields)).toContain(id);
		expect(get(pendingValues)[id]).toBe(0.5);
		expect(get(originalValues)[id]).toBe(field.default);
	});

	it('does not resubmit an unchanged fractional legacy count with another risk edit', async () => {
		const input = renderField({ [key]: 0.5 });
		expect(input).toHaveValue(0.5);
		markField(drawdown, 25);

		await fireEvent.click(await screen.findByRole('button', { name: 'Save all' }));
		expect(update).toHaveBeenCalledExactlyOnceWith('risk', { max_drawdown_pct: 25 });
		await waitFor(() => expect(get(originalValues)[drawdown]).toBe(25));
		expect(get(originalValues)[id]).toBe(0.5);
	});
});
