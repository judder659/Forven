import type { ArchiveConfig, ArchiveFolderTest, ArchiveJob, StorageStatus } from '$lib/api/storage';
import { ApiError } from '$lib/api/core';
import type { ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';
import { formatBytes, formatCount } from '$lib/components/data-manager/format';

// The parent Settings route needs only the guard flags. Keep the path, ticket
// and recovery passphrase inside the mounted Data panel.
export const STORAGE_GUARD = Symbol('storage navigation guard');
export type StorageGuard = { dirty: boolean; saving: boolean };
export type ArchiveConfirmation = 'save' | 'disconnect' | 'run';
export type StorageAction = ArchiveConfirmation | 'load' | 'refresh' | 'browse' | 'test' | 'preview' | 'poll';

export const NEW_ARCHIVE: ArchiveConfig = {
	directory: '', minimum_days: 90, backups: true, results: true, automatic: false, remove_local: false,
};

export function directBackups(config: ArchiveConfig): boolean {
	return config.backups && config.automatic && config.remove_local;
}

export function archiveChanged(draft: ArchiveConfig, saved: ArchiveConfig | null): boolean {
	const original = saved ?? NEW_ARCHIVE;
	return (Object.keys(NEW_ARCHIVE) as (keyof ArchiveConfig)[]).some((key) => draft[key] !== original[key]);
}

export function requiresFolderTest(draft: ArchiveConfig, saved: ArchiveConfig | null): boolean {
	if (!saved || draft.directory !== saved.directory) return true;
	return draft.remove_local && (
		!saved.remove_local || (draft.backups && !saved.backups) || (draft.results && !saved.results)
		|| draft.minimum_days < saved.minimum_days
	);
}

export function folderIssue(directory: string): string | null {
	if (!directory.trim()) return 'Enter an existing private folder on the machine running Forven.';
	if (directory.length > 2048 || directory.includes('://') || directory.split(/[\\/]/).includes('..')
		|| /^(?:\/|[A-Za-z]:[\\/])$/.test(directory) || directory !== directory.trim() || /[\u0000-\u001f\u007f]/.test(directory)
		|| !/^(?:\/(?![\\/])|[A-Za-z]:[\\/](?![\\/]))/.test(directory)) {
		return 'Use a full local path or mapped drive. Mount a network share first. URLs and UNC paths are unsupported.';
	}
	return null;
}

export function settingsIssue(
	draft: ArchiveConfig, saved: ArchiveConfig | null, test: ArchiveFolderTest | null,
	phrase: string, repeated: string,
): string | null {
	const pathIssue = folderIssue(draft.directory);
	if (pathIssue) return pathIssue;
	if (!Number.isInteger(draft.minimum_days) || draft.minimum_days < 1 || draft.minimum_days > 36500) {
		return 'Choose a whole number of days from 1 to 36,500.';
	}
	if (!draft.backups && !draft.results) return 'Include scheduled backups, completed results or both.';
	if (requiresFolderTest(draft, saved) && (!test?.ticket || test.directory !== draft.directory)) {
		return 'Test this folder before saving.';
	}
	if (draft.remove_local && test?.same_volume) return 'Choose and test a folder on a different drive before removing local copies.';
	if (draft.directory !== saved?.directory) {
		const length = Array.from(phrase.trim()).length;
		if (length < 14 || length > 1024) return 'Use 14 to 1,024 characters, excluding leading and trailing spaces.';
		if (phrase !== repeated) return 'The two recovery passphrases must match.';
	}
	return null;
}

export function previewReady(job: ArchiveJob | null): job is ArchiveJob {
	return job?.kind === 'preview' && job.state === 'complete' && Boolean(job.id)
		&& Number.isSafeInteger(job.total_files) && job.total_files > 0
		&& Number.isSafeInteger(job.total_bytes) && job.total_bytes >= 0;
}

export function storageConfirmation(
	action: ArchiveConfirmation, config: ArchiveConfig, job: ArchiveJob | null, connecting: boolean,
): ConfirmDialogSpec {
	const rows: [string, string][] = [['Archive folder', config.directory]];
	if (action === 'disconnect') return {
		title: 'Disconnect this archive?', cta: 'Disconnect archive', rows,
		warn: 'Future database backups will use local storage. Check local free space. Existing copies will stay where they are. Keep your recovery passphrase.',
	};
	if (action === 'run' && job) {
		rows.push(['Eligible files', formatCount(job.total_files)], ['Before compression', formatBytes(job.total_bytes)]);
		return {
			title: 'Start this transfer?', cta: 'Start transfer', rows,
			warn: config.remove_local
				? 'Forven will remove eligible local originals only after it reads back and verifies each encrypted copy. Keep your recovery passphrase.'
				: 'Forven will encrypt and verify a copy of each eligible file. Local originals will stay in place.',
			danger: config.remove_local, phrase: config.remove_local ? 'REMOVE LOCAL COPIES' : undefined,
		};
	}
	const automaticRemoval = config.automatic && config.remove_local;
	const direct = directBackups(config);
	rows.push(['Database backups', direct ? 'Direct to encrypted archive' : 'Local snapshot'],
		['Schedule', config.automatic ? 'Automatic' : 'Manual only'],
		['Eligible files', [config.backups && 'Scheduled backups', config.results && 'Completed results'].filter(Boolean).join(' · ')],
		['Minimum age', `${formatCount(config.minimum_days)} days`],
		['Local originals', config.remove_local ? 'Remove after verification' : 'Keep']);
	return {
		title: automaticRemoval ? 'Enable automatic removal?' : connecting ? 'Connect this archive?' : 'Save this archive policy?',
		cta: connecting ? 'Connect archive' : 'Save archive settings', rows,
		warn: [
			connecting && 'Store your recovery passphrase separately. You will need it to restore files on another device.',
			config.automatic && 'Scheduled transfers run without a manual preview.',
			direct && 'Scheduled and pre-upgrade backups go directly to this drive. No local copy is made. A failed backup pauses an upgrade.',
			automaticRemoval && config.results && 'Forven will automatically remove eligible results after verifying their encrypted copies.',
		].filter(Boolean).join(' '),
		danger: automaticRemoval, phrase: automaticRemoval ? 'ENABLE AUTO REMOVAL' : undefined,
	};
}

// A remote operator may still enter a mounted path by hand. Only the
// picker endpoint can return this specific local-desktop restriction.
const LOCAL_PICKER_ONLY = 'Open Settings on localhost to use the desktop folder picker.';

export function operatorAccessDenied(error: unknown, action: StorageAction): boolean {
	if (!(error instanceof ApiError)) return false;
	if (action === 'browse' && error.status === 403 && error.message === LOCAL_PICKER_ONLY) return false;
	return error.status === 401 || error.status === 403;
}

// Keep API response bodies out of the form. Validation errors can contain the
// rejected input, including private paths and credentials.
export function storageFailure(action: StorageAction, error: unknown): string {
	const status = error instanceof ApiError ? error.status : 0;
	if (operatorAccessDenied(error, action)) return 'Operator access is required. Sign in with your operator key and retry.';
	if (action === 'browse') {
		if (status === 403) return LOCAL_PICKER_ONLY + ' You can also type the folder path here.';
		if (status === 409) return 'A folder picker is already open. Check the desktop running Forven.';
		if (status === 408) return 'The folder picker timed out. Browse again or type the path.';
		if (status === 400) return 'Choose a private folder on a mounted or mapped drive outside the Forven installation, profile and results.';
		if (status === 501 || status === 503) return 'The desktop folder picker is unavailable. Type the full path on the computer running Forven.';
		return 'Could not read the folder selection. Check the Forven desktop or type the path here.';
	}
	if (status === 409) return 'Storage settings or the preview changed. Reload the saved settings and review them before retrying.';
	if (action === 'test') return 'Folder test failed. Check the original drive and choose a writable folder outside the Forven installation, profile and results.';
	if (action === 'save' && (status === 400 || status === 422)) {
		return 'Settings were refused. Test the folder again and check the age, file choices and recovery passphrase.';
	}
	if (action === 'load' || action === 'poll' || action === 'refresh') return 'Storage status unavailable. Check your connection and retry.';
	return 'Could not confirm the change. Reload storage status before trying again.';
}

export function validStatus(value: StorageStatus): boolean {
	const config = value?.archive;
	const backup = value?.database_backup;
	return typeof value?.revision === 'string' && Boolean(value.revision) && typeof value.usage?.scanning === 'boolean'
		&& (value.backup_route == null || value.backup_route === 'local'
			|| (value.backup_route === 'direct' && !!config && directBackups(config)))
		&& (backup == null || (value.backup_route === 'direct' && ['running', 'error', 'verified'].includes(backup.state)
			&& ['scheduled', 'pre-migration'].includes(backup.reason) && typeof backup.message === 'string'
			&& (backup.verified_at == null || Number.isFinite(Date.parse(backup.verified_at)))
			&& (backup.state !== 'verified' || (!!backup.verified_at && !!backup.file))))
		&& (config === null || (typeof config?.directory === 'string' && !!config.directory
			&& Number.isInteger(config.minimum_days)
			&& [config.backups, config.results, config.automatic, config.remove_local].every((v) => typeof v === 'boolean')))
		&& (value.job === null || (typeof value.job?.id === 'string' && !!value.job.id
			&& ['preview', 'transfer'].includes(value.job.kind) && ['running', 'complete', 'error'].includes(value.job.state)));
}
