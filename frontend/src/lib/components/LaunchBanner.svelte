<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { resumeWarning } from '$lib/utils/resumableTasks';
	import { goto } from '$app/navigation';
	import {
		getResumableTasks,
		resumeTask,
		type ResumableTask,
	} from '$lib/api/diagnostics';

	let tasks: ResumableTask[] = [];
	export let visible = false;
	export let expanded = true;
	let dismissed = false;
	let loading = false;
	let error = '';
	let actionError = '';
	let destroyed = false;
	let resumingAll = false;
	let pollTimer: ReturnType<typeof setInterval> | null = null;

	const POLL_MS = 60_000;
	const SESSION_KEY = 'forven.launch_banner.dismissed';

	async function refresh() {
		if (dismissed || destroyed || loading) return;
		loading = true;
		error = '';
		try {
			const res = await getResumableTasks();
			if (!destroyed) tasks = res.tasks ?? [];
		} catch (err) {
			tasks = [];
			error = err instanceof Error ? err.message : 'Failed to check resumable runs.';
		} finally {
			loading = false;
		}
	}

	async function handleResumeAll() {
		if (loading || resumingAll || needsReview || tasks.length === 0) return;
		resumingAll = true;
		actionError = '';
		const failures: string[] = [];
		try {
			for (const t of tasks) {
				if (destroyed) break;
				try {
					await resumeTask(t.id);
				} catch (err) {
					failures.push(`${t.display_id ?? '#' + t.id} — ${err instanceof Error ? err.message : 'Resume failed.'}`);
				}
			}
			await refresh();
			actionError = failures.join(' · ');
		} finally {
			resumingAll = false;
		}
	}

	function handleDismiss() {
		dismissed = true;
		try {
			sessionStorage.setItem(SESSION_KEY, '1');
		} catch {
			// sessionStorage unavailable (e.g. in Tauri restricted context); just dismiss for the lifetime of this mount.
		}
	}

	function openDiagnostics() {
		goto('/diagnostics');
	}

	onMount(() => {
		try {
			dismissed = sessionStorage.getItem(SESSION_KEY) === '1';
		} catch {
			dismissed = false;
		}
		void refresh();
		pollTimer = setInterval(() => {
			if (!resumingAll) void refresh();
		}, POLL_MS);
	});

	onDestroy(() => {
		destroyed = true;
		if (pollTimer !== null) {
			clearInterval(pollTimer);
			pollTimer = null;
		}
	});

	$: needsReview = tasks.some(task => Boolean(resumeWarning(task)));
	$: visible = !dismissed && (tasks.length > 0 || Boolean(actionError));
	$: countLabel = tasks.length === 1 ? '1 interrupted run' : `${tasks.length} interrupted runs`;
</script>

{#if expanded && visible}
	<div
		class="border-b border-sc-line bg-sc-panel2 text-sc-ink2 px-3 py-1 flex items-center justify-between gap-3"
		role="status"
	>
		<div class="flex items-center gap-3 min-w-0">
			<svg class="w-4 h-4 text-sc-accent shrink-0" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
				<path d="M12 2L1 21h22L12 2zm0 4.83L19.53 19H4.47L12 6.83zM11 10v4h2v-4h-2zm0 6v2h2v-2h-2z" />
			</svg>
			<div class="min-w-0">
				<div class="text-xs font-medium">
					{tasks.length ? countLabel : 'Review interrupted runs'}{needsReview ? ' · Review individually' : ''}
				</div>
			</div>
		</div>
		<div class="flex items-center gap-2 shrink-0">
			<button
				type="button"
				class="rounded-md text-[11px] border border-sc-line2 text-sc-ink2 px-2.5 py-1 hover:bg-yellow-500/10 transition-colors disabled:opacity-60"
				title={needsReview ? 'Review these runs individually in Diagnostics' : 'Re-queue interrupted tasks from the previous session'} on:click={handleResumeAll}
				disabled={resumingAll || loading || needsReview || !tasks.length}
			>
				{resumingAll ? 'Resuming…' : 'Resume all'}
			</button>
			<button
				type="button"
				class="rounded-md text-[11px] border border-sc-line2 text-sc-ink2 px-2.5 py-1 hover:bg-sc-panel2 hover:text-sc-ink transition-colors"
				on:click={openDiagnostics}
			>
				Review
			</button>
			<button
				type="button"
				class="text-[11px] text-sc-ink3 hover:text-sc-ink px-2 transition-colors"
				on:click={handleDismiss}
				aria-label="Dismiss"
			>
				✕
			</button>
		</div>
	</div>
	{#if actionError || error}
		<div role="alert" class="border-b border-red-900 bg-red-500/5 text-red-400 px-4 py-1.5 text-[11px]">
			{actionError} {error}
		</div>
	{/if}
{/if}
