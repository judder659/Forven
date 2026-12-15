import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
	chooseArchiveFolder, disconnectArchive, getStorageStatus, previewArchive, refreshStorageUsage, runArchive,
	saveArchiveSettings, testArchiveFolder, type ArchiveConfig,
} from '$lib/api/storage';

const fetchApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/core', () => ({ fetchApi }));

describe('private operator storage API', () => {
	const config: ArchiveConfig = {
		directory: '/mnt/drive/forven', minimum_days: 90, backups: true, results: true,
		automatic: false, remove_local: false,
	};
	const signal = new AbortController().signal;
	beforeEach(() => { fetchApi.mockReset().mockResolvedValue({ revision: 'v1' }); });

	it('opens the host folder picker with an empty, cancellable request and a desktop timeout', async () => {
		fetchApi.mockResolvedValueOnce({ directory: null });
		await expect(chooseArchiveFolder(signal)).resolves.toEqual({ directory: null });
		expect(fetchApi.mock.calls).toEqual([['/system/storage/archive/browse', {
			signal, method: 'POST', body: '{}', timeoutMs: 195_000,
		}]]);
	});

	it('uses cancellable status reads and separate, revision-bound mutations', async () => {
		await getStorageStatus(signal);
		await refreshStorageUsage(signal);
		await testArchiveFolder(config.directory, signal);
		await previewArchive('v1', signal);
		await runArchive('v1', 'reviewed-preview', signal);
		await disconnectArchive('v1', signal);
		const post = (suffix: string, payload: object) => [
			'/system/storage/' + suffix, { signal, method: 'POST', body: JSON.stringify(payload) },
		];
		expect(fetchApi.mock.calls).toEqual([
			['/system/storage', { signal, cache: 'no-store' }],
			post('refresh', {}),
			post('archive/test', { directory: config.directory }),
			post('archive/preview', { revision: 'v1' }),
			post('archive/run', { revision: 'v1', preview_id: 'reviewed-preview' }),
			post('archive/disconnect', { revision: 'v1' }),
		]);
	});

	it('sends only allowlisted fields in the PUT body and never retries an uncertain save', async () => {
		const draft = { ...config, repeated: 'do not send', revision: 'wrong', ticket: 'changed', extra: true };
		fetchApi.mockRejectedValueOnce(new Error('interrupted'));
		await expect(saveArchiveSettings(draft, 'v1', 'ticket', 'test only phrase', signal)).rejects.toThrow('interrupted');
		expect(fetchApi).toHaveBeenCalledTimes(1);
		const [url, options] = fetchApi.mock.calls[0];
		expect(url).toBe('/system/storage/archive');
		expect(options.method).toBe('PUT');
		expect(options.signal).toBe(signal);
		expect(JSON.parse(options.body)).toEqual({ ...config, revision: 'v1', ticket: 'ticket', passphrase: 'test only phrase' });
		await saveArchiveSettings(config, 'v2', null, null, signal);
		expect(JSON.parse(fetchApi.mock.calls[1][1].body)).toEqual({ ...config, revision: 'v2', ticket: null, passphrase: null });
	});
});
