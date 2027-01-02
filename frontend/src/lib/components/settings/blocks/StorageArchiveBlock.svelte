<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import {
		chooseArchiveFolder, disconnectArchive, getStorageStatus, previewArchive, refreshStorageUsage, runArchive,
		saveArchiveSettings, testArchiveFolder, type ArchiveConfig, type ArchiveFolderTest, type StorageStatus,
	} from '$lib/api/storage';
	import ConfirmDialog, { type ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';
	import { formatBytes, formatCount } from '$lib/components/data-manager/format';
	import {
		archiveChanged, directBackups, folderIssue, NEW_ARCHIVE, operatorAccessDenied, previewReady, requiresFolderTest, settingsIssue,
		STORAGE_GUARD, storageConfirmation, storageFailure, validStatus,
		type ArchiveConfirmation, type StorageAction, type StorageGuard,
	} from '$lib/settings/storage';

	const notifyGuard = getContext<((state: StorageGuard) => void) | undefined>(STORAGE_GUARD);
	let status: StorageStatus | null = null;
	let draft: ArchiveConfig = { ...NEW_ARCHIVE };
	let folder: ArchiveFolderTest | null = null;
	// A newly mounted folder can resolve to the same drive as local files.
	// A known conflict must survive discarding form edits until a fresh test.
	let sameDrive: string | null = null;
	let configuredTestFailed = false;
	let phrase = '';
	let repeated = '';
	let busy: StorageAction | null = null;
	let error = '';
	let feedback = '';
	let stale = false;
	let conflict = false;
	let confirmation: { action: ArchiveConfirmation; spec: ConfirmDialogSpec; revision: string; previewId?: string } | null = null;
	let poll: ReturnType<typeof setTimeout> | undefined;
	const lifetime = new AbortController();

	$: saved = status?.archive ?? null;
	$: usage = status?.usage;
	$: job = status?.job ?? null;
	$: direct = status?.backup_route === 'direct';
	$: backup = status?.database_backup;
	$: running = job?.state === 'running' || backup?.state === 'running';
	$: lowDisk = usage?.free_bytes != null && usage.required_bytes != null && usage.free_bytes < usage.required_bytes;
	$: connecting = !saved || draft.directory !== saved.directory;
	$: dirty = archiveChanged(draft, saved) || !!phrase || !!repeated;
	$: needsTest = requiresFolderTest(draft, saved);
	$: pathIssue = folderIssue(draft.directory);
	$: copyOnly = folder?.same_volume || sameDrive === draft.directory;
	$: issue = draft.remove_local && (copyOnly || (!connecting && configuredTestFailed))
		? 'Choose and test a folder on a different drive before removing local copies.'
		: settingsIssue(draft, saved, folder, phrase, repeated);
	$: writing = busy === 'save' || busy === 'run' || busy === 'preview' || busy === 'disconnect';
	$: notifyGuard?.({ dirty, saving: writing || !!confirmation });
	$: locked = !!confirmation || running || stale || (!!busy && busy !== 'poll');
	$: removalHeld = saved?.remove_local && (configuredTestFailed || saved.directory === sameDrive);
	$: canRun = !!saved && !running && !dirty && !busy && !stale && !removalHeld && previewReady(job);

	function forgetTest(): void {
		folder = null;
		phrase = repeated = '';
	}

	function resetForm(): void {
		draft = { ...(status?.archive ?? NEW_ARCHIVE) };
		forgetTest();
		feedback = '';
		error = '';
	}

	function editDirectory(value: string): void {
		forgetTest();
		draft.directory = value;
		feedback = error = '';
	}

	function scheduleRead(): void {
		clearTimeout(poll);
		if (!lifetime.signal.aborted && !stale && !confirmation
			&& (status?.usage.scanning || status?.job?.state === 'running' || status?.database_backup?.state === 'running')) {
			poll = setTimeout(() => void request('poll'), 2500);
		}
	}

	function review(action: ArchiveConfirmation): void {
		if (!status || busy || locked) return;
		if (action === 'save' && (!dirty || issue)) return;
		if (action === 'run' && !canRun) return;
		if (action === 'disconnect' && (!saved || dirty)) return;
		clearTimeout(poll);
		confirmation = {
			action, revision: status.revision, previewId: status.job?.id,
			spec: storageConfirmation(action, action === 'save' ? draft : saved!, job, connecting),
		};
	}

	function cancelReview(): void {
		if (busy) return;
		confirmation = null;
		scheduleRead();
	}

	async function request(action: StorageAction): Promise<void> {
		if (busy || lifetime.signal.aborted) return;
		const signal = lifetime.signal;
		const revision = status?.revision;
		const review = confirmation;
		const testedSameDrive = folder?.same_volume ? folder.directory : null;
		if (action !== 'load' && (!revision || stale)) return;
		if (action === 'browse' && locked) return;
		if (action === 'test' && (pathIssue || locked)) return;
		if (action === 'preview' && (!saved || dirty || locked || removalHeld)) return;
		if (action === 'run' || action === 'save' || action === 'disconnect') {
			if (!review || review.action !== action || review.revision !== revision || running) return;
			if (action === 'run' && (!canRun || job?.id !== review.previewId)) return;
			if (action === 'save' && (!dirty || issue)) return;
			if (action === 'disconnect' && (!saved || dirty)) return;
		}
		clearTimeout(poll);
		busy = action;
		if (action !== 'browse') {
			error = '';
			if (action !== 'poll') feedback = '';
		}
		try {
			if (action === 'browse') {
				const result = await chooseArchiveFolder(signal);
				if (signal.aborted || result?.directory === null) return;
				if (typeof result?.directory !== 'string' || folderIssue(result.directory)) {
					throw new Error('Invalid folder selection');
				}
				// Cancel and reselecting the same folder preserve its test and passphrase.
				if (draft.directory !== result.directory) editDirectory(result.directory);
				return;
			}
			if (action === 'test') {
				forgetTest();
				const result = await testArchiveFolder(draft.directory, signal);
				if (signal.aborted) return;
				if (typeof result?.ticket !== 'string' || !result.ticket || !result.directory || folderIssue(result.directory)
					|| typeof result.same_volume !== 'boolean' || !Number.isSafeInteger(result.free_bytes) || result.free_bytes < 0) {
					throw new Error('Invalid folder check');
				}
				if (draft.directory !== result.directory) editDirectory(result.directory);
				if (result.directory === saved?.directory) configuredTestFailed = false;
				if (result.same_volume && result.directory === saved?.directory) sameDrive = result.directory;
				else if (sameDrive === result.directory) sameDrive = null;
				folder = result;
				return;
			}
			let next: StorageStatus;
			if (action === 'save') {
				const submit = saveArchiveSettings(draft, revision!, needsTest ? folder!.ticket : null, connecting ? phrase : null, signal);
				forgetTest();
				next = await submit;
			} else if (action === 'disconnect') {
				next = await disconnectArchive(revision!, signal);
			} else if (action === 'preview') {
				next = await previewArchive(revision!, signal);
			} else if (action === 'run') {
				next = await runArchive(revision!, review!.previewId!, signal);
			} else if (action === 'refresh') {
				next = await refreshStorageUsage(signal);
			} else {
				next = await getStorageStatus(signal);
			}
			if (signal.aborted) return;
			if (!validStatus(next)) throw new Error('Invalid storage response');
			const savedChange = action === 'save' || action === 'disconnect';
			if (dirty && !savedChange && status && next.revision !== status.revision) {
				stale = conflict = true;
				error = 'The saved archive changed elsewhere. Review your edits before discarding them and reloading.';
				return;
			}
			const replace = !status || savedChange || status.revision !== next.revision;
			if (next.archive?.directory !== saved?.directory) {
				configuredTestFailed = false;
				sameDrive = next.archive?.directory === testedSameDrive ? testedSameDrive : null;
			}
			status = next;
			stale = conflict = false;
			if (replace) resetForm();
			if (action === 'save') feedback = 'Archive settings saved.';
			if (action === 'disconnect') feedback = 'Archive disconnected. All files have been kept.';
		} catch (reason) {
			if (signal.aborted) return;
			if (action === 'test' && draft.directory === saved?.directory) configuredTestFailed = true;
			if (operatorAccessDenied(reason, action)) {
				status = null;
				sameDrive = null;
				conflict = false;
				resetForm();
				stale = true;
			}
			error = storageFailure(action, reason);
			// Never retry a write automatically after an uncertain response.
			if (action !== 'test' && action !== 'browse') stale = true;
		} finally {
			busy = null;
			confirmation = null;
			scheduleRead();
		}
	}

	onMount(() => {
		void request('load');
		return () => {
			lifetime.abort();
			clearTimeout(poll);
			forgetTest();
			notifyGuard?.({ dirty: false, saving: false });
		};
	});
</script>

<div class="grid min-w-0 gap-4 text-[13px] text-sc-ink2 [overflow-wrap:anywhere]">
	{#if !status && !error}
		<div role="status" class="grid gap-2">
			Reading local storage…
			<div class="grid grid-cols-2 gap-2 md:grid-cols-4" aria-hidden="true">
				{#each [1, 2, 3, 4] as _}<div class="h-16 rounded-md bg-sc-panel2 motion-safe:animate-pulse"></div>{/each}
			</div>
		</div>
	{/if}
	{#if error}
		<div role="alert" class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 p-3">
			<span class="min-w-0 flex-1 basis-52">{error}</span>
			{#if stale}
				<button class="terminal-button" type="button" disabled={!!busy} on:click={() => { if (conflict) resetForm(); void request('load'); }}>
					{busy === 'load' ? 'Reloading…' : conflict ? 'Discard edits and reload' : 'Retry status'}
				</button>
			{/if}
		</div>
	{/if}
	{#if status && usage}
		<div class="grid gap-2">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h3 class="text-sm font-semibold text-sc-ink">Local storage</h3>
				<button type="button" class="terminal-button" disabled={!!busy || locked || usage.scanning} on:click={() => request('refresh')}>
					{busy === 'refresh' || usage.scanning ? 'Measuring…' : 'Refresh usage'}
				</button>
			</div>
			<dl class="grid grid-cols-2 gap-2 md:grid-cols-4">
				{#each [['Databases', usage.database_bytes], ['Backups', usage.backup_bytes], ['Results', usage.results_bytes], ['Free space', usage.free_bytes]] as metric}
					<div class="min-w-0 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2">
						<dt class="text-xs text-sc-ink3">{metric[0]}</dt>
						<dd class="mt-0.5 font-plex-mono text-base font-semibold tabular-nums text-sc-ink">{formatBytes(metric[1] as number | null)}</dd>
					</div>
				{/each}
			</dl>
			{#if usage.error}
				<div role="alert" class="flex flex-wrap items-center gap-2">
					<span>{usage.error}</span>
					<button class="terminal-button" type="button" disabled={!!busy || locked || usage.scanning} on:click={() => request('refresh')}>Retry measurement</button>
				</div>
			{:else if usage.scanning}
				<p role="status" class="text-xs text-sc-ink3">Measuring local files. Unavailable totals appear as a dash.</p>
			{/if}
			{#if usage.required_bytes != null}
				<p class="text-xs" class:text-sc-ink3={!lowDisk} role={lowDisk ? 'alert' : undefined}>
					{#if direct}
						{lowDisk ? 'Low disk space. Free space for the database write log.' : 'Local reserve for the database write log ·'}
					{:else}
						{lowDisk ? 'Low disk space. Free space before the next backup.' : 'Space needed for the next backup'}
					{/if}
					{formatBytes(usage.required_bytes)}{lowDisk ? ' required.' : '.'}
				</p>
			{/if}
		</div>

		<div class="grid gap-3 border-t border-sc-line pt-4">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h3 class="text-sm font-semibold text-sc-ink">Encrypted archive</h3>
				<span class="rounded-full border border-sc-line2 bg-sc-panel2 px-2 py-1 text-xs">
					{!saved ? 'Not connected' : direct ? 'Direct to archive' : saved.automatic ? 'After scheduled backups' : 'Manual only'}
				</span>
			</div>
			{#if direct}
				<section class="grid min-w-0 gap-2 rounded-md border border-sc-line bg-sc-panel2 p-3 text-xs"
					aria-label="Database backup status" aria-live="polite">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<h4 class="font-medium text-sc-ink">Scheduled and pre-upgrade backups</h4>
						<span class:text-emerald-400={backup?.state === 'verified'} class:text-amber-400={backup?.state === 'error'}>
							{backup?.state === 'verified' ? 'Verified' : backup?.state === 'error' ? 'Failed'
								: backup?.state === 'running' ? 'In progress' : 'Awaiting first backup'}
						</span>
					</div>
					<p>Forven encrypts each snapshot on this machine and verifies it on the archive drive.
						No local snapshot or cache is created. If the drive is unavailable, the backup fails and upgrades pause.</p>
					{#if backup?.state === 'error' || backup?.state === 'running'}
						<p role={backup.state === 'error' ? 'alert' : 'status'}>
							{backup.reason === 'scheduled' ? 'Scheduled backup' : 'Pre-upgrade backup'} · {backup.message}
						</p>
					{/if}
					{#if backup?.verified_at}
						<p>Last verified <time datetime={backup.verified_at}>{new Date(backup.verified_at).toLocaleString()}</time>
							{#if backup.stored_bytes != null} · {formatBytes(backup.stored_bytes)} on the archive drive{/if}
						</p>
						{#if backup.file}<code class="break-all text-sc-ink3">{backup.file}</code>{/if}
					{:else}
						<p class="text-sc-ink3">No verified direct backup recorded for these settings.</p>
					{/if}
				</section>
			{:else if saved && directBackups(saved)}
				<p role="alert">This server has not confirmed direct backups. Check its version before relying on remote storage.</p>
			{/if}
			<fieldset class="grid min-w-0 gap-3 disabled:opacity-70" disabled={locked}>
				<legend class="sr-only">Archive settings</legend>
				<label for="archive-folder" class="font-medium text-sc-ink">Archive folder</label>
				<div class="flex flex-wrap items-center gap-2">
					<input class="terminal-input min-w-0 flex-1 basis-56" id="archive-folder" type="text" value={draft.directory}
						autocomplete="off" autocapitalize="off" spellcheck="false" aria-describedby="archive-folder-help"
						placeholder="Full folder path" on:input={(event) => editDirectory(event.currentTarget.value)} />
					<div class="flex flex-wrap items-center gap-2">
						<button type="button" class="terminal-button inline-flex items-center gap-1.5" disabled={!!busy}
							aria-describedby="archive-folder-help" on:click={() => request('browse')}>
							<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
								stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
								<path d="M3 18V6a2 2 0 0 1 2-2h4l3 3h7a2 2 0 0 1 2 2v2" />
								<path d="M3 18a2 2 0 0 0 2 2h13a2 2 0 0 0 2-1.5l2-7.5H7a2 2 0 0 0-2 1.5L3 18Z" />
							</svg>
							{busy === 'browse' ? 'Choosing…' : 'Browse…'}
						</button>
						<button type="button" class="terminal-button" disabled={!!pathIssue || !!busy} on:click={() => request('test')}>
							{busy === 'test' ? 'Testing…' : 'Test folder'}
						</button>
					</div>
				</div>
				<p class="text-xs text-sc-ink3" id="archive-folder-help">
					Browse opens a folder picker on the computer running Forven. For network storage, mount or map the drive there first.
					Use its local path with spaces. Forven creates a separate folder inside it when you connect.
				</p>
				{#if busy === 'browse'}
					<p role="status" class="text-xs">Choose a private folder or cancel in the folder picker on the Forven desktop.</p>
				{/if}
				{#if draft.directory && pathIssue}<p role="alert">{pathIssue}</p>{/if}
				{#if folder}
					<div role="status" class="rounded-md border border-sc-line bg-sc-panel2 p-3">
						<p class="font-medium text-sc-ink">Folder verified · {formatBytes(folder.free_bytes)} free</p>
					</div>
				{/if}
				{#if copyOnly}
					<p role="status" class="rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-xs">
						This is the same drive as local files. It cannot protect against drive failure or reliably free space. Only copying is available.
					</p>
				{/if}
				{#if connecting && folder}
					<div class="grid min-w-0 gap-3 sm:grid-cols-2">
						<label class="grid min-w-0 gap-1">
							New recovery passphrase
							<input class="terminal-input min-w-0 w-full" type="password" autocomplete="new-password" minlength="14"
								aria-describedby="archive-recovery" bind:value={phrase} />
						</label>
						<label class="grid min-w-0 gap-1">
							Confirm recovery passphrase
							<input class="terminal-input min-w-0 w-full" type="password" autocomplete="new-password" minlength="14"
								aria-describedby="archive-recovery" bind:value={repeated} />
						</label>
					</div>
					<p id="archive-recovery" class="text-xs">
						Use 14 to 1,024 characters. Keep the passphrase separately. Restoring on another device requires it.
					</p>
				{/if}
				{#if saved || folder}
					<div class="grid gap-3 border-t border-sc-line pt-3">
						<div class="flex flex-wrap items-center gap-x-5 gap-y-2">
							<label class="flex items-center gap-2"><input type="checkbox" bind:checked={draft.backups} /> Scheduled backups</label>
							<label class="flex items-center gap-2"><input type="checkbox" bind:checked={draft.results} /> Completed results</label>
							<label class="flex flex-wrap items-center gap-2">
								Minimum age
								<input class="terminal-input w-24" type="number" min="1" max="36500" step="1" bind:value={draft.minimum_days} /> days
							</label>
						</div>
						<p class="text-xs text-sc-ink3">
							Only completed results from archived or rejected strategies qualify. Active, pinned and recent results stay local.
						</p>
						<label class="flex items-start gap-2">
							<input class="mt-0.5" type="checkbox" bind:checked={draft.automatic} />
							Run automatically on the backup schedule, without a manual preview
						</label>
						<label class="flex items-start gap-2">
							<input class="mt-0.5" type="checkbox" bind:checked={draft.remove_local} disabled={copyOnly && !draft.remove_local} />
							Remove eligible local originals after verification
						</label>
						{#if draft.remove_local}
							<p class="rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-xs">
								{#if directBackups(draft)}
									Scheduled and pre-upgrade snapshots go straight to the archive. Keep the drive connected and
									store the recovery passphrase separately. Existing local backups stay in place until you review a manual transfer.
								{:else if draft.backups}
									Manual transfers keep the latest scheduled backup locally as a verified encrypted copy.
									Other backup types stay local.
								{/if}
								{#if draft.results}Eligible results are removed locally only after read-back verification.{/if}
							</p>
						{/if}
					</div>
				{/if}
				{#if dirty && issue && !pathIssue && (saved || folder)}
					<p role="status" class="text-xs">{issue}</p>
				{/if}
				{#if dirty || saved}
					<div class="flex flex-wrap items-center gap-2">
						<button type="button" class="terminal-button" disabled={!dirty || !!issue || !!busy} on:click={() => review('save')}>
							{busy === 'save' ? 'Saving…' : connecting ? 'Connect archive' : 'Save archive settings'}
						</button>
						{#if dirty}
							<button type="button" class="terminal-button" on:click={resetForm}>Discard archive edits</button>
							<span class="text-xs text-sc-ink3">Save archive edits here, separately from other settings.</span>
						{:else if saved}
							<button type="button" class="terminal-button" disabled={!!busy} on:click={() => review('disconnect')}>Disconnect archive</button>
						{/if}
					</div>
				{/if}
			</fieldset>
			{#if feedback && !dirty}<p role="status">{feedback}</p>{/if}
		</div>

		{#if saved}
			<div class="grid gap-3 border-t border-sc-line pt-4">
				<div class="flex flex-wrap items-center justify-between gap-2">
					<h3 class="text-sm font-semibold text-sc-ink">Manual transfer</h3>
					<button type="button" class="terminal-button" disabled={locked || !!busy || dirty || removalHeld} on:click={() => request('preview')}>
						{busy === 'preview' ? 'Requesting preview…' : 'Preview transfer'}
					</button>
				</div>
				{#if removalHeld}
					<p role="alert">Local removal is on hold. Test the folder on a separate drive or save a copy-only policy.</p>
				{/if}
				{#if job}
					<div class="grid gap-2 rounded-md border border-sc-line bg-sc-panel2 p-3" role={job.state === 'error' ? 'alert' : 'status'}>
						<p class="font-medium text-sc-ink">
							{job.kind === 'preview' ? 'Preview' : 'Transfer'} · {job.state === 'running' ? 'In progress' : job.state === 'error' ? 'Stopped' : 'Complete'}
						</p>
						{#if job.kind === 'preview' && job.state === 'complete'}
							<p>{formatCount(job.total_files)} eligible files · {formatBytes(job.total_bytes)} before compression</p>
							{#if !job.total_files}<p>No eligible files yet. Check the included files and minimum age.</p>{/if}
						{:else if job.kind === 'transfer'}
							<p>{formatCount(job.verified_files)} of {formatCount(job.total_files)} files verified · {formatBytes(job.verified_bytes)} verified · {formatBytes(job.freed_bytes)} freed</p>
							{#if running && job.total_files > 0}
								<progress class="w-full" aria-label="Files verified" value={job.verified_files} max={job.total_files}></progress>
							{/if}
						{/if}
						{#if job.skipped_files}<p>{formatCount(job.skipped_files)} files skipped.</p>{/if}
						{#if job.message}<p>{job.message}</p>{/if}
					</div>
				{:else}
					<p class="text-xs text-sc-ink3">Preview the eligible files and size before starting a transfer. A preview leaves all files in place.</p>
				{/if}
				{#if previewReady(job)}
					<div class="flex flex-wrap items-center gap-2">
						<button class="terminal-button" type="button" disabled={!canRun || !!confirmation} on:click={() => review('run')}>Review transfer</button>
						{#if dirty}<span class="text-xs">Save or discard your archive edits first.</span>{/if}
					</div>
				{/if}
			</div>
		{/if}
		<details class="border-t border-sc-line pt-3 text-xs">
			<summary class="cursor-pointer font-medium text-sc-ink">Restore an archive offline</summary>
			<p class="mt-2">Replace ARCHIVE with the path to one .fva file and NEW_DIRECTORY with a folder that does not yet exist.</p>
			<code class="my-2 block rounded bg-sc-panel2 p-2 font-plex-mono">python -m forven storage restore ARCHIVE --to NEW_DIRECTORY</code>
			<p>Enter the recovery passphrase only when prompted. Keep the live databases separate from restored files.</p>
		</details>
	{/if}
</div>

{#if confirmation}
	<ConfirmDialog spec={confirmation.spec} busy={!!busy} on:cancel={cancelReview} on:confirm={() => confirmation && request(confirmation.action)} />
{/if}
