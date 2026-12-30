import { fetchApi } from './core';

export interface ArchiveConfig {
	directory: string;
	minimum_days: number;
	backups: boolean;
	results: boolean;
	automatic: boolean;
	remove_local: boolean;
}

export interface ArchiveFolderTest {
	directory: string;
	free_bytes: number;
	same_volume: boolean;
	ticket: string;
}

export interface ArchiveJob {
	id: string;
	kind: 'preview' | 'transfer';
	state: 'running' | 'complete' | 'error';
	total_files: number;
	total_bytes: number;
	verified_files: number;
	verified_bytes: number;
	freed_bytes: number;
	skipped_files: number;
	message: string;
	finished_at: string | null;
}

export interface DatabaseBackup {
	state: 'running' | 'error' | 'verified';
	reason: 'scheduled' | 'pre-migration';
	started_at: string;
	finished_at: string | null;
	message: string;
	verified_at: string | null;
	file: string | null;
	bytes: number | null;
	stored_bytes: number | null;
}

export interface StorageStatus {
	revision: string;
	archive: ArchiveConfig | null;
	backup_route?: 'local' | 'direct';
	database_backup?: DatabaseBackup | null;
	usage: {
		database_bytes: number | null;
		backup_bytes: number | null;
		results_bytes: number | null;
		free_bytes: number | null;
		required_bytes: number | null;
		scanning: boolean;
		error: string | null;
	};
	job: ArchiveJob | null;
}

const base = '/system/storage';

export function getStorageStatus(signal?: AbortSignal): Promise<StorageStatus> {
	return fetchApi(base, { signal, cache: 'no-store' });
}

function post<T>(endpoint: string, payload: object, signal?: AbortSignal): Promise<T> {
	return fetchApi(`${base}/${endpoint}`, { signal, method: 'POST', body: JSON.stringify(payload) });
}

export function refreshStorageUsage(signal?: AbortSignal): Promise<StorageStatus> {
	return post('refresh', {}, signal);
}

/** Browse on the Forven host. A cancelled dialog returns a null directory. */
export function chooseArchiveFolder(signal?: AbortSignal): Promise<{ directory: string | null }> {
	return fetchApi(`${base}/archive/browse`, {
		signal, method: 'POST', body: '{}', timeoutMs: 195_000,
	});
}

export function testArchiveFolder(directory: string, signal?: AbortSignal): Promise<ArchiveFolderTest> {
	return post('archive/test', { directory }, signal);
}

export function saveArchiveSettings(
	config: ArchiveConfig,
	revision: string,
	ticket: string | null,
	passphrase: string | null,
	signal?: AbortSignal,
): Promise<StorageStatus> {
	// Keep the local passphrase confirmation and any response-only fields out of the request.
	const { directory, minimum_days, backups, results, automatic, remove_local } = config;
	return fetchApi(`${base}/archive`, {
		signal, method: 'PUT',
		body: JSON.stringify({ revision, directory, minimum_days, backups, results, automatic, remove_local, ticket, passphrase }),
	});
}

export function disconnectArchive(revision: string, signal?: AbortSignal): Promise<StorageStatus> {
	return post('archive/disconnect', { revision }, signal);
}

export function previewArchive(revision: string, signal?: AbortSignal): Promise<StorageStatus> {
	return post('archive/preview', { revision }, signal);
}

export function runArchive(revision: string, previewId: string, signal?: AbortSignal): Promise<StorageStatus> {
	return post('archive/run', { revision, preview_id: previewId }, signal);
}
