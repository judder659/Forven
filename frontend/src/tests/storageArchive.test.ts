import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { ApiError } from '$lib/api/core';
import type { ArchiveConfig, ArchiveJob, StorageStatus } from '$lib/api/storage';
import { clearDirty, dirtyFields, markField, pendingValues } from '$lib/settings/dirty';
import { folderIssue, NEW_ARCHIVE, previewReady, requiresFolderTest, settingsIssue } from '$lib/settings/storage';
import SettingsPage from '../routes/settings/+page.svelte';
import StorageArchiveBlock from '$lib/components/settings/blocks/StorageArchiveBlock.svelte';

const api = vi.hoisted(() => ({
	getStorageStatus: vi.fn(), refreshStorageUsage: vi.fn(), testArchiveFolder: vi.fn(), chooseArchiveFolder: vi.fn(),
	saveArchiveSettings: vi.fn(), previewArchive: vi.fn(), runArchive: vi.fn(), disconnectArchive: vi.fn(),
}));
vi.mock('$lib/api/storage', () => api);
vi.mock('$lib/api', () => ({
	getSettings: vi.fn().mockResolvedValue({ trading_mode: 'paper', risk: {}, pipeline: {} }),
	getForvenDashboard: vi.fn().mockResolvedValue({}), getSettingsAuditLog: vi.fn().mockResolvedValue([]),
}));
const nav = vi.hoisted(() => ({
	guard: null as null | ((navigation: { cancel: () => void; to: { url: URL } }) => void),
}));
vi.mock('$app/navigation', () => ({ beforeNavigate: (cb: typeof nav.guard) => { nav.guard = cb; }, goto: vi.fn() }));

const archive: ArchiveConfig = { ...NEW_ARCHIVE, directory: '/mnt/archive' };
const folder = { directory: archive.directory, same_volume: false, free_bytes: 4096, ticket: 'folder-proof' };
const usage = {
	database_bytes: 8192, backup_bytes: 0, results_bytes: null, free_bytes: 2048, required_bytes: 4096,
	scanning: false, error: null,
};
const preview: ArchiveJob = {
	id: 'preview-88', kind: 'preview', state: 'complete', total_files: 3, total_bytes: 4096,
	verified_files: 0, verified_bytes: 0, freed_bytes: 0, skipped_files: 0, message: '', finished_at: '2026-01-01',
};
const status = (config: ArchiveConfig | null = archive, job: ArchiveJob | null = null, revision = 'r1'): StorageStatus =>
	({ archive: config, revision, usage, job });
const phrase = 'isolated test phrase';
const go = () => screen.getByTestId('confirm-dialog-go') as HTMLButtonElement;
const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;
const type = (el: HTMLElement, value: string) => fireEvent.input(el, { target: { value } });
const pathField = () => screen.getByLabelText('Archive folder') as HTMLInputElement;
const removal = () => screen.getByLabelText(/Remove eligible/) as HTMLInputElement;
const toggle = (el: HTMLElement) => fireEvent.click(el);

async function open(initial: StorageStatus = status()) {
	api.getStorageStatus.mockResolvedValue(initial);
	const view = render(StorageArchiveBlock);
	await screen.findByLabelText('Archive folder');
	return view;
}

beforeEach(() => {
	for (const fn of Object.values(api)) fn.mockReset();
	api.testArchiveFolder.mockResolvedValue(folder);
	clearDirty();
	window.history.replaceState(null, '', '/settings');
});
afterEach(() => {
	cleanup();
	clearDirty();
	vi.useRealTimers();
	vi.restoreAllMocks();
});

describe('archive policy boundaries', () => {
	it('distinguishes the last good remote file from a failed backup without probing the drive', async () => {
		const active = { ...archive, automatic: true, remove_local: true };
		await open({
			...status(active), backup_route: 'direct',
			usage: { ...usage, required_bytes: 1024 },
			database_backup: {
				state: 'error', reason: 'pre-migration', started_at: '2026-01-02T02:30:00Z',
				finished_at: '2026-01-02T02:30:03Z', message: 'Reconnect the original drive.',
				verified_at: '2026-01-01T02:30:03Z', file: 'forven-scheduled-example.fva', bytes: 5000, stored_bytes: 1024,
			},
		});
		expect(screen.getByText('Direct to archive')).toBeTruthy();
		const panel = within(screen.getByRole('region', { name: 'Database backup status' }));
		expect(panel.getByRole('alert').textContent).toContain('Reconnect the original drive.');
		expect(panel.getByText('Failed')).toBeTruthy();
		expect(panel.getByText(/Last verified/)).toBeTruthy();
		expect(panel.getByText('forven-scheduled-example.fva')).toBeTruthy();
		expect(screen.getByText(/Local reserve for the database write log/)).toBeTruthy();
		expect(screen.queryByText(/stays local as a verified/)).toBeNull();
		expect(api.testArchiveFolder).not.toHaveBeenCalled();
	});

	it('does not present a configured drive as a verified backup', async () => {
		await open({ ...status({ ...archive, automatic: true, remove_local: true }), backup_route: 'direct', database_backup: null });
		expect(screen.getByText('Awaiting first backup')).toBeTruthy();
		expect(screen.getByText(/No verified direct backup recorded/)).toBeTruthy();
		expect(screen.queryByText('Verified')).toBeNull();
	});

	it('keeps direct backup status separate from the transfer worker', async () => {
		await open({ ...status({ ...archive, automatic: true, remove_local: true }, preview), backup_route: 'direct',
			database_backup: {
				state: 'running', reason: 'scheduled', started_at: '2026-01-02T02:30:00Z', finished_at: null,
				message: 'Verifying encrypted copy.', verified_at: null, file: null, bytes: null, stored_bytes: null,
			},
		});
		expect(screen.getByText(/Verifying encrypted copy/)).toBeTruthy();
		expect(button('Review transfer').disabled).toBe(true);
		expect(api.runArchive).not.toHaveBeenCalled();
	});

	it('requires an absolute mounted or mapped folder and validated age and file selection', () => {
		for (const path of ['/', 'C:/', '/drive/../data', 'folder', 'https://site/archive', '\\\\host\\share', '//host/share', '/archive\n', '  /mnt', 'D:relative']) {
			expect(folderIssue(path)).toBeTruthy();
		}
		for (const path of ['/mnt/vault', 'Z:\\Archive', 'X:/Archive']) expect(folderIssue(path)).toBeNull();
		for (const invalid of [' '.repeat(15), 'x'.repeat(13) + ' ', 'x'.repeat(1025)]) {
			expect(settingsIssue(archive, null, folder, invalid, invalid)).toContain('14 to 1,024');
		}
		for (const valid of ['x'.repeat(14), 'x'.repeat(1024)]) {
			expect(settingsIssue(archive, null, folder, valid, valid)).toBeNull();
		}
		for (const age of [0, -1, 1.5, 36501, NaN]) {
			expect(settingsIssue({ ...archive, minimum_days: age }, archive, null, '', '')).toContain('whole number');
		}
		expect(settingsIssue({ ...archive, results: false, backups: false }, archive, null, '', '')).toContain('Include');
		expect(settingsIssue(archive, null, { ...folder, directory: '/elsewhere' }, phrase, phrase)).toContain('Test this folder');
	});

	it('requires a fresh test for every change that expands local removal', () => {
		const current = { ...archive, remove_local: true, results: false };
		expect(requiresFolderTest(current, archive)).toBe(true);
		expect(requiresFolderTest({ ...current, results: true }, current)).toBe(true);
		expect(requiresFolderTest({ ...current, minimum_days: 89 }, current)).toBe(true);
		expect(requiresFolderTest({ ...current, minimum_days: 91 }, current)).toBe(false);
		expect(requiresFolderTest({ ...current, remove_local: false, results: true }, current)).toBe(false);
		expect(settingsIssue(current, archive, { ...folder, same_volume: true }, '', '')).toContain('different drive');
	});

	it('permits only nonempty, measurable, completed previews for manual use', () => {
		expect(previewReady(preview)).toBe(true);
		for (const change of [{ kind: 'transfer' }, { state: 'error' }, { state: 'running' }, { id: '' },
			{ total_files: 0 }, { total_bytes: NaN }, { total_files: 1.1 }]) {
			expect(previewReady({ ...preview, ...change } as ArchiveJob)).toBe(false);
		}
	});
});

describe('archive folder picker', () => {
	it('changes only the draft and still requires an explicit folder test, passphrase and review', async () => {
		await open(status(null));
		expect(screen.getByText(/mount or map/i)).toBeTruthy();
		const directory = '/mnt/Backup drive/Private folder';
		api.chooseArchiveFolder.mockResolvedValue({ directory });
		await toggle(button('Browse…'));
		expect(api.chooseArchiveFolder).toHaveBeenCalledWith(expect.any(AbortSignal));
		expect(pathField().value).toBe(directory);
		expect(button('Test folder').disabled).toBe(false);
		expect(button('Connect archive').disabled).toBe(true);
		expect(api.testArchiveFolder).not.toHaveBeenCalled();
		expect(get(pendingValues)).toEqual({});
		api.testArchiveFolder.mockResolvedValue({ ...folder, directory });
		await toggle(button('Test folder'));
		expect(api.testArchiveFolder).toHaveBeenCalledWith(directory, expect.any(AbortSignal));
		expect(button('Connect archive').disabled).toBe(true);
		for (const el of screen.getAllByLabelText(/recovery passphrase/)) await type(el, phrase);
		await toggle(button('Connect archive'));
		expect(screen.getByRole('dialog').textContent).toContain(directory);
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});

	it('preserves the tested path, typed passphrases and policy on cancellation or reselecting the same folder', async () => {
		await open(status(null));
		await type(pathField(), archive.directory);
		await toggle(button('Test folder'));
		for (const el of screen.getAllByLabelText(/recovery passphrase/)) await type(el, phrase);
		await toggle(screen.getByLabelText('Completed results'));
		for (const directory of [null, archive.directory]) {
			api.chooseArchiveFolder.mockResolvedValueOnce({ directory });
			await toggle(button('Browse…'));
			expect(pathField().value).toBe(archive.directory);
			expect((screen.getByLabelText('Completed results') as HTMLInputElement).checked).toBe(false);
			for (const el of screen.getAllByLabelText(/recovery passphrase/)) expect((el as HTMLInputElement).value).toBe(phrase);
			expect(button('Connect archive').disabled).toBe(false);
		}
		api.chooseArchiveFolder.mockResolvedValueOnce({ directory: 'Z:/Archive' });
		await toggle(button('Browse…'));
		expect(pathField().value).toBe('Z:/Archive');
		expect(screen.queryByLabelText('New recovery passphrase')).toBeNull();
		expect(button('Connect archive').disabled).toBe(true);
		expect(api.testArchiveFolder).toHaveBeenCalledOnce();
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});

	it('keeps a same-drive removal hold across cancellation, picking elsewhere and discarding edits', async () => {
		await open(status({ ...archive, remove_local: true }, preview));
		api.testArchiveFolder.mockResolvedValue({ ...folder, same_volume: true });
		await toggle(button('Test folder'));
		api.chooseArchiveFolder.mockResolvedValueOnce({ directory: null }).mockResolvedValueOnce({ directory: '/mnt/extra' });
		await toggle(button('Browse…'));
		expect(screen.getByText(/drive failure/)).toBeTruthy();
		expect(button('Review transfer').disabled).toBe(true);
		await toggle(button('Browse…'));
		expect(button('Review transfer').disabled).toBe(true);
		await toggle(button('Discard archive edits'));
		expect(button('Review transfer').disabled).toBe(true);
		expect(api.runArchive).not.toHaveBeenCalled();
	});

	it.each([
		[409, /already open/], [408, /timed out/], [400, /mounted|mapped/],
		[501, /unavailable/], [503, /unavailable/], [500, /type the path/i],
	] as const)('keeps manual entry available on HTTP %s without exposing error details', async (code, message) => {
		await open();
		api.chooseArchiveFolder.mockRejectedValueOnce(new ApiError(code, phrase));
		await toggle(button('Browse…'));
		expect(screen.getByText(message)).toBeTruthy();
		expect(document.body.textContent).not.toContain(phrase);
		expect(screen.queryByText('Retry status')).toBeNull();
		expect(pathField().matches(':disabled')).toBe(false);
		expect(pathField().value).toBe(archive.directory);
		await type(pathField(), '/mnt/other');
		expect(button('Test folder').disabled).toBe(false);
		expect(api.chooseArchiveFolder).toHaveBeenCalledOnce();
		expect(api.testArchiveFolder).not.toHaveBeenCalled();
	});

	it('distinguishes a remote browser from revoked access and hides the form only on lost access', async () => {
		await open();
		api.chooseArchiveFolder
			.mockRejectedValueOnce(new ApiError(403, 'Open Settings on localhost to use the desktop folder picker.'))
			.mockRejectedValueOnce(new ApiError(403, phrase));
		await toggle(button('Browse…'));
		expect(screen.getByText(/localhost/)).toBeTruthy();
		expect(pathField().matches(':disabled')).toBe(false);
		await toggle(button('Browse…'));
		expect(screen.getByText(/Operator access is required/)).toBeTruthy();
		expect(document.body.textContent).not.toContain(phrase);
		expect(screen.queryByLabelText('Archive folder')).toBeNull();
	});

	it('ignores malformed selections and never clears the draft on an unsuccessful picker response', async () => {
		await open();
		await type(pathField(), '/local/edit');
		for (const result of [{}, { directory: '../bad' }, { directory: 'smb://host/share' }, { directory: 4 }]) {
			api.chooseArchiveFolder.mockResolvedValueOnce(result);
			await toggle(button('Browse…'));
			expect(pathField().value).toBe('/local/edit');
			expect(button('Test folder').disabled).toBe(false);
			expect(document.body.textContent).not.toContain('smb://');
		}
	});

	it('prevents duplicate pickers, cancels on unmount and ignores a late selection', async () => {
		const view = await open();
		let finish!: (value: unknown) => void;
		api.chooseArchiveFolder.mockReturnValue(new Promise(resolve => { finish = resolve; }));
		const browse = button('Browse…');
		browse.click();
		browse.click();
		await tick();
		expect(api.chooseArchiveFolder).toHaveBeenCalledOnce();
		const signal = api.chooseArchiveFolder.mock.calls[0][0] as AbortSignal;
		expect(signal.aborted).toBe(false);
		expect(screen.getByText(/cancel in the folder picker/i)).toBeTruthy();
		expect(pathField().matches(':disabled')).toBe(true);
		view.unmount();
		expect(signal.aborted).toBe(true);
		finish({ directory: '/mnt/late' });
		await tick();
		expect(api.testArchiveFolder).not.toHaveBeenCalled();
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});
});

describe('Storage & archives operator controls', () => {
	it('loads local counts once, distinguishes missing from zero and retries failed measurements', async () => {
		await open({ ...status(null), usage: { ...usage, error: 'Cannot measure results. Retry.' } });
		expect(screen.getByText('0 B')).toBeTruthy();
		expect(screen.getByText('—')).toBeTruthy();
		expect(screen.getByText(/Low disk space/)).toBeTruthy();
		expect(api.getStorageStatus).toHaveBeenCalledTimes(1);
		for (const call of Object.values(api).filter((x) => x !== api.getStorageStatus)) expect(call).not.toHaveBeenCalled();
		api.refreshStorageUsage.mockResolvedValue(status(null));
		await toggle(button('Retry measurement'));
		expect(api.refreshStorageUsage).toHaveBeenCalledOnce();
		expect(screen.queryByText('Cannot measure results. Retry.')).toBeNull();
	});

	it('requires matching recovery entries after a test, invalidates the old folder, and clears secrets on save', async () => {
		await open(status(null));
		await type(pathField(), archive.directory);
		await toggle(button('Test folder'));
		expect(api.testArchiveFolder).toHaveBeenCalledWith(archive.directory, expect.any(AbortSignal));
		await type(screen.getByLabelText('New recovery passphrase'), phrase);
		await type(screen.getByLabelText('Confirm recovery passphrase'), phrase + 'x');
		expect(button('Connect archive').disabled).toBe(true);
		expect(screen.getByText(/must match/)).toBeTruthy();
		await type(pathField(), '/different');
		expect(screen.queryByLabelText('New recovery passphrase')).toBeNull();
		expect(button('Connect archive').disabled).toBe(true);
		await type(pathField(), archive.directory);
		await toggle(button('Test folder'));
		expect((screen.getByLabelText('New recovery passphrase') as HTMLInputElement).value).toBe('');
		for (const el of screen.getAllByLabelText(/recovery passphrase/)) await type(el, phrase);
		await toggle(button('Connect archive'));
		expect(screen.getByRole('dialog').textContent).not.toContain(phrase);
		expect(screen.getByRole('dialog').textContent).not.toContain(folder.ticket);
		expect(get(dirtyFields).size).toBe(0);
		await toggle(button('Cancel'));
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
		api.saveArchiveSettings.mockResolvedValue(status(archive, null, 'r2'));
		await toggle(button('Connect archive'));
		await toggle(go());
		expect(api.saveArchiveSettings).toHaveBeenCalledWith(archive, 'r1', folder.ticket, phrase, expect.any(AbortSignal));
		expect(screen.queryByLabelText('New recovery passphrase')).toBeNull();
		expect(screen.getByText('Archive settings saved.')).toBeTruthy();
		expect(get(pendingValues)).toEqual({});
	});

	it('keeps a same-volume folder available for copies and disallows local removal', async () => {
		api.testArchiveFolder.mockResolvedValue({ ...folder, same_volume: true });
		await open(status(null));
		await type(pathField(), archive.directory);
		await toggle(button('Test folder'));
		expect(screen.getByText(/drive failure/)).toBeTruthy();
		expect(removal().disabled).toBe(true);
		for (const el of screen.getAllByLabelText(/recovery passphrase/)) await type(el, phrase);
		expect(button('Connect archive').disabled).toBe(false);
		api.saveArchiveSettings.mockResolvedValue(status(archive, null, 'r2'));
		await toggle(button('Connect archive'));
		await toggle(go());
		expect(screen.getByText(/drive failure/)).toBeTruthy();
		expect(removal().disabled).toBe(true);
	});

	it('holds an existing removal preview when a remounted folder is now on the same volume', async () => {
		api.testArchiveFolder.mockResolvedValue({ ...folder, same_volume: true });
		await open(status({ ...archive, remove_local: true }, preview));
		await toggle(button('Test folder'));
		expect(button('Review transfer').disabled).toBe(true);
		expect(button('Preview transfer').disabled).toBe(true);
		expect(removal().disabled).toBe(false);
		await type(pathField(), '/elsewhere');
		api.testArchiveFolder.mockResolvedValue({ ...folder, directory: '/elsewhere', same_volume: true });
		await toggle(button('Test folder'));
		await toggle(button('Discard archive edits'));
		expect(button('Review transfer').disabled).toBe(true);
		await toggle(removal());
		await toggle(button('Save archive settings'));
		api.saveArchiveSettings.mockResolvedValue(status(archive, null, 'r2'));
		await toggle(go());
		expect(api.saveArchiveSettings).toHaveBeenCalledWith(archive, 'r1', null, null, expect.any(AbortSignal));
		expect(api.runArchive).not.toHaveBeenCalled();
	});

	it('holds transfers after a failed check of an existing removal destination until it verifies again', async () => {
		await open(status({ ...archive, remove_local: true }, preview));
		api.testArchiveFolder.mockRejectedValueOnce(new ApiError(400, phrase));
		await toggle(button('Test folder'));
		expect(screen.getByText(/Folder test failed/)).toBeTruthy();
		expect(document.body.textContent).not.toContain(phrase);
		expect(button('Review transfer').disabled).toBe(true);
		expect(button('Disconnect archive').disabled).toBe(false);
		await toggle(button('Test folder'));
		expect(button('Review transfer').disabled).toBe(false);
		expect(api.runArchive).not.toHaveBeenCalled();
	});

	it('hides private fields when operator access is revoked and never echoes the failed request', async () => {
		await open(status(null));
		await type(pathField(), archive.directory);
		await toggle(button('Test folder'));
		for (const el of screen.getAllByLabelText(/recovery passphrase/)) await type(el, phrase);
		api.refreshStorageUsage.mockRejectedValue(new ApiError(401, phrase));
		await toggle(button('Refresh usage'));
		expect(screen.getByText(/Operator access is required/)).toBeTruthy();
		expect(document.body.textContent).not.toContain(phrase);
		expect(screen.queryByLabelText('Archive folder')).toBeNull();
		await toggle(button('Retry status'));
		expect(pathField().value).toBe('');
		expect(screen.queryByLabelText('New recovery passphrase')).toBeNull();
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});

	it('requires a fresh test and extra typed confirmation for automatic removal, then retires the old preview', async () => {
		await open(status(archive, preview));
		await toggle(screen.getByLabelText(/Run automatically/));
		await toggle(removal());
		expect(button('Save archive settings').disabled).toBe(true);
		expect(button('Review transfer').disabled).toBe(true);
		await toggle(button('Test folder'));
		expect(screen.queryByLabelText('New recovery passphrase')).toBeNull();
		await toggle(button('Save archive settings'));
		expect(go().disabled).toBe(true);
		await type(screen.getByTestId('confirm-dialog-phrase'), 'ENABLE');
		expect(go().disabled).toBe(true);
		await type(screen.getByTestId('confirm-dialog-phrase'), 'ENABLE AUTO REMOVAL');
		const next = { ...archive, automatic: true, remove_local: true };
		api.saveArchiveSettings.mockResolvedValue(status(next, null, 'r2'));
		await toggle(go());
		expect(api.saveArchiveSettings).toHaveBeenCalledWith(next, 'r1', folder.ticket, null, expect.any(AbortSignal));
		expect(screen.queryByText('Review transfer')).toBeNull();
		expect(api.runArchive).not.toHaveBeenCalled();
	});

	it('requires a reviewed preview, exact preview id and explicit removal confirmation', async () => {
		const config = { ...archive, remove_local: true };
		await open(status(config));
		api.previewArchive.mockResolvedValue(status(config, preview));
		await toggle(button('Preview transfer'));
		expect(api.previewArchive).toHaveBeenCalledWith('r1', expect.any(AbortSignal));
		await toggle(button('Review transfer'));
		expect(screen.getByTestId('confirm-dialog-rows').textContent).toContain('4.00 KB');
		expect(screen.getByTestId('confirm-dialog-rows').textContent).toContain('3');
		expect(go().disabled).toBe(true);
		expect(api.runArchive).not.toHaveBeenCalled();
		await type(screen.getByTestId('confirm-dialog-phrase'), 'REMOVE LOCAL COPIES');
		api.runArchive.mockResolvedValue(status(config, { ...preview, kind: 'transfer', state: 'running', verified_files: 1 }));
		await toggle(go());
		expect(api.runArchive).toHaveBeenCalledWith('r1', preview.id, expect.any(AbortSignal));
		expect(screen.getByText(/1 of 3 files verified/)).toBeTruthy();
		expect(button('Preview transfer').disabled).toBe(true);
	});

	it('does not replay writes or reflect private errors and confirms disconnection separately', async () => {
		await open(status(archive, preview));
		api.runArchive.mockRejectedValue(new Error(phrase));
		await toggle(button('Review transfer'));
		await toggle(go());
		expect(document.body.textContent).not.toContain(phrase);
		expect(button('Review transfer').disabled).toBe(true);
		api.getStorageStatus.mockResolvedValue(status(archive, { ...preview, kind: 'transfer' }));
		await toggle(button('Retry status'));
		expect(api.runArchive).toHaveBeenCalledOnce();
		expect(screen.queryByText('Review transfer')).toBeNull();
		await toggle(button('Disconnect archive'));
		expect(screen.getByRole('dialog').textContent).toContain('stay where they are');
		expect(api.disconnectArchive).not.toHaveBeenCalled();
		api.disconnectArchive.mockResolvedValue(status(null, null, 'r3'));
		await toggle(go());
		expect(api.disconnectArchive).toHaveBeenCalledWith('r1', expect.any(AbortSignal));
		expect(screen.getByText(/All files have been kept/)).toBeTruthy();
	});

	it('shows actionable operator failures, retains a draft on conflicting revisions and requires explicit reload', async () => {
		api.getStorageStatus.mockRejectedValueOnce(new ApiError(403, phrase)).mockResolvedValue(status());
		render(StorageArchiveBlock);
		expect(await screen.findByText(/Operator access is required/)).toBeTruthy();
		expect(document.body.textContent).not.toContain(phrase);
		await toggle(button('Retry status'));
		await type(pathField(), '/local-edit');
		api.refreshStorageUsage.mockResolvedValue(status({ ...archive, directory: '/external' }, null, 'r2'));
		await toggle(button('Refresh usage'));
		expect(pathField().value).toBe('/local-edit');
		expect(screen.getByText(/changed elsewhere/)).toBeTruthy();
		api.getStorageStatus.mockResolvedValue(status({ ...archive, directory: '/external' }, null, 'r2'));
		await toggle(button('Discard edits and reload'));
		expect(pathField().value).toBe('/external');
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});

	it('polls only while work is pending, aborts on unmount and never submits a transfer on status reads', async () => {
		vi.useFakeTimers();
		api.getStorageStatus.mockResolvedValueOnce({ ...status(), usage: { ...usage, scanning: true } })
			.mockResolvedValueOnce(status(archive, { ...preview, state: 'running' })).mockResolvedValue(status(archive, preview));
		const view = render(StorageArchiveBlock);
		await tick();
		await vi.advanceTimersByTimeAsync(12_000);
		expect(api.getStorageStatus).toHaveBeenCalledTimes(3);
		expect(api.runArchive).not.toHaveBeenCalled();
		const signal = api.getStorageStatus.mock.calls[0][0];
		expect(signal.aborted).toBe(false);
		api.refreshStorageUsage.mockResolvedValue({ ...status(), usage: { ...usage, scanning: true } });
		await toggle(button('Refresh usage'));
		view.unmount();
		await tick();
		expect(signal.aborted).toBe(true);
		await vi.advanceTimersByTimeAsync(5000);
		expect(api.getStorageStatus).toHaveBeenCalledTimes(3);
	});
});

describe('Settings Data integration', () => {
	it('protects local archive edits across navigation without discarding other pending settings', async () => {
		api.getStorageStatus.mockResolvedValue(status());
		const scroll = vi.fn();
		const priorScroll = HTMLElement.prototype.scrollIntoView;
		HTMLElement.prototype.scrollIntoView = scroll;
		onTestFinished(() => { HTMLElement.prototype.scrollIntoView = priorScroll; });
		window.history.replaceState(null, '', '/settings#data/group-data-archive');
		render(SettingsPage);
		const dialog = () => within(document.querySelector<HTMLElement>('[role="dialog"]')!);
		await waitFor(() => expect(document.getElementById('archive-folder')).toBeTruthy());
		const field = document.querySelector<HTMLInputElement>('#archive-folder')!;
		expect(field.labels?.[0]?.textContent).toBe('Archive folder');
		expect(scroll).toHaveBeenCalledWith({ block: 'start' });
		expect(document.querySelector('section[id^="group-data-"]')?.id).toBe('group-data-archive');
		await type(field, '/draft');
		expect(get(dirtyFields).size).toBe(0);
		const unload = new Event('beforeunload', { cancelable: true });
		window.dispatchEvent(unload);
		expect(unload.defaultPrevented).toBe(true);
		const cancel = vi.fn();
		nav.guard!({ cancel, to: { url: new URL('http://localhost/approval') } });
		await tick();
		expect(cancel).toHaveBeenCalledOnce();
		await toggle(dialog().getByText('Stay on page'));
		const area = document.querySelector<HTMLSelectElement>('select[aria-label="Settings area"]')!;
		await fireEvent.change(area, { target: { value: 'trading' } });
		expect(area.value).toBe('data');
		await toggle(dialog().getByText('Stay on page'));
		window.location.hash = '#system';
		await waitFor(() => expect(window.location.hash).toBe('#data/group-data-archive'));
		expect(field.isConnected).toBe(true);
		expect(field.value).toBe('/draft');
		await toggle(dialog().getByText('Stay on page'));
		markField('risk.max_daily_loss_pct', 0.1);
		await toggle(screen.getByTestId('settings-show-changed'));
		await toggle(dialog().getByText('Discard & leave'));
		await waitFor(() => expect(document.getElementById('archive-folder')).toBeNull());
		expect(get(pendingValues)['risk.max_daily_loss_pct']).toBe(0.1);
		expect(api.saveArchiveSettings).not.toHaveBeenCalled();
	});

	it('finds the section by name without registering a synthetic global setting', async () => {
		const Search = (await import('$lib/components/settings/shell/SettingsSearch.svelte')).default;
		render(Search);
		await type(screen.getByLabelText('Search settings'), 'archives');
		await toggle(screen.getByText('Storage & archives'));
		expect(window.location.hash).toBe('#data/group-data-archive');
	});
});
