import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ProprStatus } from '$lib/api/propr';
import ProprConnection from '$lib/components/propr/ProprConnection.svelte';

const api = vi.hoisted(() => ({
	clearProprApiKey: vi.fn(), setProprApiKey: vi.fn(), getProprStatus: vi.fn(), runProprConnectionTest: vi.fn()
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/propr', () => api);
vi.mock('$lib/stores/toasts', () => ({ addToast: toast }));

const sensitive = 'PRIVATE_VALUE_8234';
const initial: ProprStatus = {
	enabled: true, api_key_configured: false, credential_revision: '', environment_key: false,
	base_url: 'https://invalid.test', connected: false
};
const connected: ProprStatus = {
	...initial, api_key_configured: true, credential_revision: 'revision-one', connected: true,
	account_id: 'account-' + sensitive, orders_allowed: false, closes_allowed: true
};
const next = { ...connected, credential_revision: 'revision-two' };
const success = () => ({
	ok: true, base_url: sensitive, checks: ['user', 'attempts', 'account', 'positions'].map(name => ({ name, ok: true, detail: sensitive }))
});

function view(status = connected, mirrorEnabled = false, stale = false) {
	const refresh = vi.fn();
	api.getProprStatus.mockResolvedValue(status);
	const rendered = render(ProprConnection, { props: { status, stale, refresh, mirrorEnabled } });
	return { ...rendered, refresh };
}

const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;
const confirm = () => screen.getByTestId('confirm-dialog-go');
const input = () => screen.getByLabelText(/API key$/, { selector: 'input' }) as HTMLInputElement;
const paste = () => fireEvent.input(input(), { target: { value: '  ' + sensitive + '  ' } });
const noLeak = () => {
	expect(document.body.textContent).not.toContain(sensitive);
	expect(document.body.innerHTML).not.toContain(sensitive);
	expect(JSON.stringify(toast.mock.calls)).not.toContain(sensitive);
	expect(JSON.stringify(localStorage)).not.toContain(sensitive);
	expect(JSON.stringify(sessionStorage)).not.toContain(sensitive);
};

beforeEach(() => {
	vi.resetAllMocks();
	api.setProprApiKey.mockResolvedValue({ ok: true, status: connected });
	api.clearProprApiKey.mockResolvedValue({ ok: true });
	api.runProprConnectionTest.mockResolvedValue(success());
});
afterEach(cleanup);

describe('Connection and permissions', () => {
	it('never exposes a disabled integration or contacts a venue on mount', () => {
		const { container } = view({ enabled: false });
		expect(container.textContent?.trim()).toBe('');
		for (const fn of Object.values(api)) expect(fn).not.toHaveBeenCalled();
	});

	it('shows entries and exits independently and withdraws both when stale or unverified', async () => {
		const { rerender } = view();
		const permissions = within(screen.getByRole('region', { name: 'Account permissions' }));
		expect(permissions.getByText('New positions').parentElement?.textContent).toContain('Blocked');
		expect(permissions.getByText('Exits and cancellations').parentElement?.textContent).toContain('Allowed');
		await rerender({ stale: true });
		expect(permissions.getAllByText('Unverified')).toHaveLength(2);
		expect(button('Test connection').disabled).toBe(true);
		await rerender({ stale: false, status: { ...connected, account_error: sensitive } });
		expect(permissions.getAllByText('Unverified')).toHaveLength(2);
		await rerender({ status: { ...connected, orders_allowed: true, closes_allowed: undefined } });
		expect(permissions.getByText('New positions').parentElement?.textContent).toContain('Allowed');
		expect(permissions.getByText('Exits and cancellations').parentElement?.textContent).toContain('Unverified');
		noLeak();
	});

	it('offers only a read test for environment overrides and unknown key sources', async () => {
		const { rerender } = view({ ...connected, environment_key: true });
		expect(screen.getByText(/takes priority/)).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Remove key' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Replace key' })).toBeNull();
		await fireEvent.click(button('Test connection'));
		expect(await screen.findByText(/All four connection checks passed/)).toBeTruthy();
		await rerender({ status: { ...connected, environment_key: undefined } });
		expect(screen.getByText('Source unknown')).toBeTruthy();
		expect(screen.queryByLabelText('Replacement API key')).toBeNull();
		expect(api.setProprApiKey).not.toHaveBeenCalled();
		expect(api.clearProprApiKey).not.toHaveBeenCalled();
		noLeak();
	});
});

describe('Key changes', () => {
	it('saves only the trimmed key and verifies fresh local settings before refreshing once', async () => {
		const { refresh } = view(initial);
		expect(input().type).toBe('password');
		expect(input().autocomplete).toBe('off');
		expect(button('Save key').disabled).toBe(true);
		expect(screen.queryByText('Test connection')).toBeNull();
		await paste();
		noLeak();
		api.getProprStatus.mockResolvedValueOnce(initial).mockResolvedValueOnce(connected);
		await fireEvent.click(button('Save key'));
		expect(await screen.findByText(/Propr key saved/)).toBeTruthy();
		expect(api.setProprApiKey).toHaveBeenCalledExactlyOnceWith(sensitive, '');
		expect(api.getProprStatus.mock.calls).toEqual([[false], [false]]);
		expect(refresh).toHaveBeenCalledOnce();
		expect(input().value).toBe('');
		expect(api.runProprConnectionTest).not.toHaveBeenCalled();
		noLeak();
	});

	it('keeps a draft in this panel when hidden or refreshed, and confirms before switching accounts', async () => {
		const { container, rerender, refresh } = view(connected, true);
		await paste();
		container.hidden = true;
		await rerender({ status: { ...connected, account_value: 750 } });
		container.hidden = false;
		expect(input().value.trim()).toBe(sensitive);
		await fireEvent.click(button('Replace key'));
		expect(screen.getByRole('dialog').textContent).toContain('mirror may send trades');
		expect(api.setProprApiKey).not.toHaveBeenCalled();
		noLeak();
		await fireEvent.click(button('Cancel'));
		expect(input().value.trim()).toBe(sensitive);
		api.getProprStatus.mockResolvedValueOnce(connected).mockResolvedValueOnce(next);
		await fireEvent.click(button('Replace key'));
		await fireEvent.click(confirm());
		await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
		expect(api.setProprApiKey).toHaveBeenCalledExactlyOnceWith(sensitive, 'revision-one');
		expect(input().value).toBe('');
		noLeak();
	});

	it('requires a review for initial setup while the mirror is enabled', async () => {
		view(initial, true);
		await paste();
		await fireEvent.click(button('Save key'));
		expect(screen.getByRole('dialog').textContent).toContain('mirror on');
		await fireEvent.click(button('Cancel'));
		expect(api.setProprApiKey).not.toHaveBeenCalled();
	});

	it('warns about unmanaged open positions and requires confirmation to remove a key', async () => {
		const { refresh } = view();
		await fireEvent.click(button('Remove key'));
		expect(screen.getByRole('dialog').textContent).toContain('Positions and orders stay open');
		await fireEvent.click(button('Cancel'));
		expect(api.clearProprApiKey).not.toHaveBeenCalled();
		api.getProprStatus.mockResolvedValueOnce(connected).mockResolvedValueOnce({ ...initial, credential_revision: 'two' });
		await fireEvent.click(button('Remove key'));
		await fireEvent.click(confirm());
		expect(await screen.findByText('Saved Propr key removed.')).toBeTruthy();
		expect(api.clearProprApiKey).toHaveBeenCalledOnce();
		expect(refresh).toHaveBeenCalledOnce();
	});

	it('invalidates a draft review if the credential revision changes, even in another tab', async () => {
		const { rerender, refresh } = view();
		await paste();
		await fireEvent.click(button('Replace key'));
		await rerender({ status: next });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(button('Replace key').disabled).toBe(true);
		await fireEvent.click(button('Discard draft'));
		await fireEvent.click(button('Remove key'));
		await fireEvent.click(confirm());
		expect(await screen.findByText(/Connection settings changed/)).toBeTruthy();
		expect(api.clearProprApiKey).not.toHaveBeenCalled();
		expect(api.setProprApiKey).not.toHaveBeenCalled();
		expect(refresh).not.toHaveBeenCalled();
	});

	it.each(['timeout', 'override', 'unchanged', 'missing acknowledgement', 'contradictory status'])(
		'does not claim success after %s and reloads without replaying the request', async (failure) => {
			const { refresh } = view(initial);
			await paste();
			if (failure === 'timeout') api.setProprApiKey.mockRejectedValue(new Error(sensitive));
			if (failure === 'missing acknowledgement') api.setProprApiKey.mockResolvedValue({ ok: false });
			if (failure === 'contradictory status') api.setProprApiKey.mockResolvedValue({ ok: true, status: initial });
			api.getProprStatus.mockResolvedValueOnce(initial)
				.mockResolvedValueOnce(failure === 'unchanged' ? initial : { ...connected, environment_key: failure === 'override' });
			await fireEvent.click(button('Save key'));
			await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
			expect(screen.getByRole('alert').textContent).toMatch(/unconfirmed|environment controls/);
			expect(toast).toHaveBeenCalledWith(expect.any(String), 'warning');
			expect(api.setProprApiKey).toHaveBeenCalledOnce();
			expect(input().value).toBe('');
			noLeak();
		}
	);

	it('rechecks access after a slow preflight and refuses to send an obsolete draft', async () => {
		const { rerender, refresh } = view(initial);
		let finish!: (value: ProprStatus) => void;
		api.getProprStatus.mockReturnValueOnce(new Promise<ProprStatus>(resolve => { finish = resolve; }));
		await paste();
		await fireEvent.click(button('Save key'));
		expect(button('Saving…').disabled).toBe(true);
		await rerender({ status: next });
		finish(initial);
		expect(await screen.findByText(/Connection settings changed/)).toBeTruthy();
		expect(input().value.trim()).toBe(sensitive);
		expect(api.setProprApiKey).not.toHaveBeenCalled();
		expect(refresh).not.toHaveBeenCalled();
		noLeak();
	});

	it('keeps the draft when a preflight fails without echoing the failure', async () => {
		const { refresh } = view(initial);
		api.getProprStatus.mockRejectedValueOnce(new Error(sensitive));
		await paste();
		await fireEvent.click(button('Save key'));
		expect(await screen.findByText(/Could not verify the current settings/)).toBeTruthy();
		expect(api.setProprApiKey).not.toHaveBeenCalled();
		expect(input().value.trim()).toBe(sensitive);
		expect(refresh).not.toHaveBeenCalled();
		noLeak();
	});

	it('never mistakes an accepted deletion for a disconnected environment key', async () => {
		const { refresh } = view();
		api.getProprStatus.mockResolvedValueOnce(connected).mockResolvedValueOnce({ ...next, environment_key: true });
		await fireEvent.click(button('Remove key'));
		await fireEvent.click(confirm());
		expect(await screen.findByText(/environment controls/)).toBeTruthy();
		expect(refresh).toHaveBeenCalledOnce();
		expect(screen.queryByText('Saved Propr key removed.')).toBeNull();
	});
});

describe('Read-only connection test', () => {
	it('renders only fixed labels and pass states and clears them when the account changes', async () => {
		const { refresh, rerender } = view();
		await fireEvent.click(button('Test connection'));
		const rows = within(await screen.findByRole('list', { name: 'Connection checks' }));
		expect(rows.getAllByText('Passed')).toHaveLength(4);
		noLeak();
		await rerender({ status: { ...connected, account_id: 'another' } });
		expect(screen.queryByText(/checks passed/)).toBeNull();
		expect(screen.queryByRole('list')).toBeNull();
		expect(refresh).not.toHaveBeenCalled();
	});

	it('refuses a partial success or raw server-provided check names and details', async () => {
		view();
		api.runProprConnectionTest.mockResolvedValue({ ok: true, checks: [
			{ name: 'user', ok: false, detail: sensitive }, { name: sensitive, ok: true, detail: sensitive }
		] });
		await fireEvent.click(button('Test connection'));
		expect(await screen.findByText(/Connection incomplete/)).toBeTruthy();
		expect(screen.getByText('Failed')).toBeTruthy();
		expect(screen.getAllByText('Unverified')).toHaveLength(3);
		noLeak();
	});

	it('does not emit a private exception as feedback', async () => {
		view();
		api.runProprConnectionTest.mockRejectedValue(new Error(sensitive));
		await fireEvent.click(button('Test connection'));
		expect(await screen.findByText(/Connection test unavailable/)).toBeTruthy();
		noLeak();
	});
});
