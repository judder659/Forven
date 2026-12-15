import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { updateSettingsSection } from '$lib/api/forven';
import SettingsAreaView from '$lib/components/settings/SettingsAreaView.svelte';
import SettingsSaveBar from '$lib/components/settings/shell/SettingsSaveBar.svelte';
import { clearDirty, dirtyFields, originalValues, pendingValues } from '$lib/settings/dirty';

const request = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', async (original) => ({
	...(await original<typeof import('$lib/api/core')>()),
	fetchApi: request,
}));

beforeEach(() => {
	clearDirty();
	originalValues.set({});
	request.mockReset();
});
afterEach(cleanup);

const keys = (settings: Record<string, unknown>) => render(SettingsAreaView, {
	area: 'system', visibleSubsections: ['system-api-keys'], settings,
});

describe('Polygon data key', () => {
	it('posts only the edited secret through the dedicated route and clears the input on receipt', async () => {
		const page = keys({});
		render(SettingsSaveBar, { currentValues: {} });
		const field = page.container.querySelector<HTMLInputElement>('[id="api-keys.polygon"]')!;
		await fireEvent.input(field, { target: { value: 'example-only' } });
		expect(get(dirtyFields).has('api-keys.polygon')).toBe(true);
		request.mockResolvedValueOnce({ status: 'ok', source: 'polygon' });
		await fireEvent.click(page.getByRole('button', { name: /^save/i }));
		await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
		expect(request.mock.calls[0]).toEqual(['/settings/api-keys', {
			method: 'POST', body: JSON.stringify({ source: 'polygon', api_key: 'example-only' }),
		}]);
		await waitFor(() => expect(get(dirtyFields).size).toBe(0));
		expect(field.value).toBe('');
		expect(JSON.stringify(get(pendingValues))).not.toContain('example-only');
	});

	it('rejects missing receipts, blank keys and unexpected providers', async () => {
		request.mockResolvedValue({ status: 'ok', source: 'another' });
		await expect(updateSettingsSection('api-keys', { polygon: 'example-only' })).rejects.toThrow();
		await expect(updateSettingsSection('api-keys', { polygon: '' })).rejects.toThrow();
		await expect(updateSettingsSection('api-keys', { other: 'example-only' })).rejects.toThrow();
		expect(request).toHaveBeenCalledTimes(1);
	});

	it('shows the environment override, never probes on mount and distinguishes a network failure', async () => {
		const page = keys({ polygon_has_key: true, polygon_env_override: true });
		expect(page.getByTestId('saved-badge-api-keys.polygon')).toBeTruthy();
		expect(page.getByText(/POLYGON_API_KEY/)).toBeTruthy();
		expect(request).not.toHaveBeenCalled();
		request.mockResolvedValueOnce({
			source: 'polygon', status: 'ok', test_status: 'unavailable', tested_at: '2026-05-05T11:00:00Z',
			message: 'Could not verify Polygon. Check your connection and retry.',
		});
		await fireEvent.click(page.getByRole('button', { name: 'Test saved key' }));
		expect(request).toHaveBeenCalledWith('/settings/api-keys/polygon/test', { method: 'POST' });
		expect(await page.findByText(/connection and retry/i)).toBeTruthy();
		expect(page.queryByText(/accepted/)).toBeNull();
	});

	it('protects stored keys during edits and confirms removal before calling the API', async () => {
		const page = keys({ polygon_has_key: true });
		const field = page.container.querySelector<HTMLInputElement>('[id="api-keys.polygon"]')!;
		await fireEvent.input(field, { target: { value: 'draft-key' } });
		expect(page.getByRole('button', { name: 'Remove saved key' }).matches(':disabled')).toBe(true);
		expect(page.getByRole('button', { name: 'Test saved key' }).matches(':disabled')).toBe(true);
		await fireEvent.input(field, { target: { value: '' } });
		await fireEvent.click(page.getByRole('button', { name: 'Remove saved key' }));
		await tick();
		expect(page.getByRole('dialog').textContent).toContain('Polygon');
		expect(request).not.toHaveBeenCalled();
		request.mockResolvedValueOnce({ status: 'ok', source: 'polygon' });
		await fireEvent.click(page.getByRole('button', { name: 'Remove key' }));
		expect(request).toHaveBeenCalledWith('/settings/api-keys/polygon', { method: 'DELETE' });
	});
});
