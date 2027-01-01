import { cleanup, render } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ health: vi.fn(), notifications: vi.fn(), invalidateNotifications: vi.fn(), prefs: vi.fn(), settings: vi.fn(), getSettings: vi.fn(), access: vi.fn() }));
vi.mock('$lib/api', () => ({ checkHealth: mocks.health }));
vi.mock('$lib/api/browserAccess', () => ({
	checkAccess: mocks.access,
	accessTarget: () => new URL('http://localhost/api'),
	signIn: vi.fn(),
}));
vi.mock('$lib/stores', async () => ({ backendConnected: (await import('svelte/store')).writable(false) }));
vi.mock('$lib/stores/forvenWebSocket', async () => ({
	forvenWsConnected: (await import('svelte/store')).writable(false),
	connectForvenWs: vi.fn(), disconnectForvenWs: vi.fn(),
}));
vi.mock('$lib/stores/heartbeat', () => ({ startHeartbeat: vi.fn(), stopHeartbeat: vi.fn() }));
vi.mock('$lib/stores/processTracker', () => ({ bootstrapActiveProcesses: vi.fn() }));
vi.mock('$lib/stores/notificationRouter', () => ({ startNotificationRouter: vi.fn(), stopNotificationRouter: vi.fn() }));
vi.mock('$lib/stores/notificationPrefs', () => ({ loadNotificationPrefs: mocks.prefs }));
vi.mock('$lib/stores/toasts', () => ({ hydrateBackendNotifications: mocks.notifications, invalidateNotificationConnection: mocks.invalidateNotifications }));
vi.mock('$lib/settings/read', async () => ({
	settingsRevision: (await import('svelte/store')).writable(0),
	readSettings: mocks.getSettings,
	refreshSettings: mocks.settings,
}));
vi.mock('$app/stores', async () => ({
	page: (await import('svelte/store')).readable({ url: new URL('http://localhost/') }),
}));
vi.mock('$lib/components/Sidebar.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/forven/GlobalControlStrip.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/LaunchBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/RiskDisclaimerBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/AgentProviderBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/ThroughputSuggestionBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/ConnectionHealthBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/UpdateBanner.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/updates/WhatsNewPanel.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/updates/AfterUpdateCard.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/AIChatPanel.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/wizard/SetupWizardModal.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/settings/shell/SettingsSaveBar.svelte', () => ({ default: () => ({}) }));

import Layout from '../routes/+layout.svelte';
import { ApiError } from '$lib/api/core';
import { settingsRevision } from '$lib/settings/read';
import { backendConnected } from '$lib/stores';

beforeEach(() => {
	vi.useFakeTimers();
	for (const mock of Object.values(mocks)) mock.mockReset();
	backendConnected.set(false);
	mocks.getSettings.mockResolvedValue({ setup_wizard_completed_at: '2026-12-01T00:00:00Z' });
	mocks.access.mockResolvedValue(null);
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

it('rechecks HTTP health after the socket drops and refreshes account-side UI when HTTP returns first', async () => {
	mocks.health.mockResolvedValue({ status: 'ok' });
	const view = render(Layout, { data: { access: { granted: true, configured: true, api_required: false, operator_required: false } } });
	await vi.advanceTimersByTimeAsync(16_000);
	expect(get(backendConnected)).toBe(true);

	mocks.health.mockRejectedValue(new Error('Offline'));
	window.dispatchEvent(new Event('forven:disconnected'));
	window.dispatchEvent(new Event('forven:disconnected'));
	await vi.advanceTimersByTimeAsync(3000);
	expect(mocks.health).toHaveBeenCalledTimes(4);
	expect(get(backendConnected)).toBe(false);
	expect(view.queryByRole('button', { name: 'Sign in again' })).toBeNull();

	mocks.health.mockResolvedValue({ status: 'ok' });
	await vi.advanceTimersByTimeAsync(4000);
	expect(get(backendConnected)).toBe(true);
	expect(mocks.settings).toHaveBeenCalledOnce();
	expect(mocks.prefs).toHaveBeenCalledTimes(2);
	expect(mocks.notifications).toHaveBeenCalledTimes(2);
});

it('offers sign-in after confirming that a running tab lost operator access', async () => {
	mocks.health.mockResolvedValue({ status: 'ok' });
	const view = render(Layout, { data: { access: { granted: true, configured: true, api_required: false, operator_required: false } } });
	await vi.advanceTimersByTimeAsync(0);
	mocks.getSettings.mockRejectedValue(new ApiError(401, 'Invalid or missing operator key'));
	mocks.access.mockResolvedValue({ granted: false, configured: true, api_required: false, operator_required: true });
	settingsRevision.update(revision => revision + 1);
	await vi.advanceTimersByTimeAsync(0);
	expect(mocks.access).toHaveBeenCalledOnce();
	expect(view.getByRole('button', { name: 'Sign in again' })).toBeVisible();
	expect(get(backendConnected)).toBe(true);
});
