<script lang="ts">
	import { onMount, tick } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import type { MissionExperiment } from '$lib/api/researchMissions';
	import {
		getExperimentReview, requestExperimentReview, respondToReview, type ReviewRecord,
	} from '$lib/api/researchReviews';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import { createPoller } from '$lib/utils/polling';
	import { accessDenied, label } from './display';
	import { decisionReview, matches, matchesReceipt, permitted, recovery, reviewButtons, sameDecision, type Decision, type ReviewEdit } from './reviewDecisions';
	import ReviewEditor from './ReviewEditor.svelte';
	import ReviewFindings from './ReviewFindings.svelte';
	import ReviewHistory from './ReviewHistory.svelte';

	export let experiment: MissionExperiment;
	export let refreshToken: number;
	export let reviewVersion: number | undefined = undefined;
	export let enabled: boolean;
	export let locked: boolean;
	export let onDenied: () => void;
	export let onReviewActivity: (id: string, active: boolean) => void;

	const conflict = 'This review changed. Check the latest evidence and choose your action again.';
	const actions = ['request', 'cancel', 'reconcile'] as const;
	let record: ReviewRecord | null = null;
	let edit: ReviewEdit | null = null;
	let dialog: ConfirmSpec | null = null;
	let uncertain: Decision | null = null;
	let reading = false;
	let writing = false;
	let awaitingFresh = false;
	let issue = '';
	let warning = '';
	let success = '';
	let heading: HTMLHeadingElement;
	let feedback: HTMLDivElement;
	let mounted = false;
	let generation = 0;
	let observed = refreshToken;
	let wasEnabled = enabled;
	let observedVersion = 0;

	$: behind = reviewVersion !== undefined && reviewVersion > (record?.version ?? 0);
	$: blocked = locked || !!issue || writing || awaitingFresh || !!uncertain || behind;
	$: if (mounted && !reading && !writing && reviewVersion && reviewVersion > observedVersion) {
		observedVersion = reviewVersion;
		if (behind) void refresh();
	}
	$: if (mounted && (observed !== refreshToken || wasEnabled !== enabled)) {
		observed = refreshToken;
		wasEnabled = enabled;
		void refresh();
	}
	$: if (!writing && record && edit && !permitted(record, edit, enabled)) {
		invalidate('This action is no longer available. Review the saved evidence.');
	}
	$: if (!writing && dialog && blocked) dialog = null;

	function discard() {
		edit = dialog = uncertain = null;
		onReviewActivity(experiment.id, false);
	}

	async function focusMessage() {
		await tick();
		if (mounted) (feedback ?? heading)?.focus();
	}

	function invalidate(message: string) {
		discard();
		warning = message;
		void focusMessage();
	}

	function receive(next: ReviewRecord) {
		if (!matches(next, experiment)) throw new Error('Unmatched review receipt');
		if (record && next.version < record.version) return;
		if (edit && record && !sameDecision(record, next, edit)) invalidate(conflict);
		record = next;
		awaitingFresh = false;
		issue = '';
	}

	async function refresh() {
		if (!mounted || writing) return;
		const request = ++generation;
		reading = true;
		try {
			const next = await getExperimentReview(experiment.id);
			if (request !== generation) return;
			if (!matches(next, experiment) || next.version < Math.max(reviewVersion ?? 0, record?.version ?? 0)) {
				issue = 'The review does not match the current experiment and version. Refresh before making a decision.';
				return;
			}
			receive(next);
		} catch (error) {
			if (request !== generation) return;
			if (accessDenied(error)) return onDenied();
			issue = 'The review could not be refreshed.' + (record ? ' Showing the last saved review.' : ' The experiment remains available.');
		} finally {
			if (request === generation) reading = false;
		}
	}

	onMount(() => {
		mounted = true;
		void refresh();
		const poller = createPoller(() => {
			if (!reading && (record?.state === 'queued' || record?.state === 'running' || edit)) return refresh();
		}, 5_000, false);
		poller.start();
		return () => {
			mounted = false;
			generation++;
			poller.stop();
			if (edit || uncertain || writing) onReviewActivity(experiment.id, false);
		};
	});

	function choose(next: ReviewEdit) {
		if (!record || blocked || edit || !permitted(record, next, enabled)) return;
		success = warning = '';
		edit = next;
		onReviewActivity(experiment.id, true);
	}

	function prepare(decision: Decision) {
		if (!record || blocked || !edit || dialog || !permitted(record, edit, enabled)) return;
		dialog = decisionReview(record, decision, () => send(decision));
	}

	// A retry reuses the original route, body and command ID, even if the
	// server has already advanced to a newer version since the lost receipt.
	async function send(decision: Decision) {
		if (!record || writing || locked || issue || awaitingFresh || (uncertain && uncertain !== decision)) return;
		if (!enabled && !recovery(decision.body.action)) return;
		if (!uncertain && (behind || !edit || !permitted(record, edit, enabled) || decision.body.expected_version !== record.version)) {
			invalidate(conflict);
			await refresh();
			return;
		}
		generation++;
		reading = false;
		writing = true;
		warning = success = '';
		try {
			const next = decision.path === 'review'
				? await requestExperimentReview(decision.id, decision.body)
				: await respondToReview(decision.id, decision.body);
			if (!mounted) return;
			if (!matches(next, experiment) || !matchesReceipt(next, decision)) throw new Error('Unmatched review receipt');
			discard();
			receive(next);
			success = `Decision recorded at review version ${next.version}.`;
		} catch (error) {
			if (!mounted) return;
			if (accessDenied(error)) {
				mounted = false;
				onDenied();
				return;
			}
			if (error instanceof ApiError && error.status === 409) {
				awaitingFresh = true;
				invalidate(conflict);
			} else if (error instanceof ApiError && [400, 404, 422].includes(error.status)) {
				invalidate('The decision was declined. Check the current review and cited evidence.');
			} else {
				edit = null;
				uncertain = decision;
			}
		} finally {
			writing = false;
			dialog = null;
			if (mounted) {
				void focusMessage();
				void refresh();
			}
		}
	}

	function cancelEdit() {
		discard();
		heading.focus();
	}
</script>

<section class="grid min-w-0 gap-3 border-t border-sc-line pt-3" aria-label={'Evidence review for revision ' + experiment.revision}>
	<header class="flex flex-wrap items-baseline justify-between gap-2">
		<h5 bind:this={heading} tabindex="-1" class="scroll-mt-20 text-sm font-semibold text-sc-ink">Evidence review</h5>
		{#if record}
			<span role="status" class="text-xs">{label(record.state)} · Review version {record.version}</span>
		{/if}
	</header>
	<p class="text-xs text-sc-ink3">Observation only · Skeptic runs an offline simulation. Independent model judgment has not been verified.</p>
	{#if !enabled}<p class="text-xs">New reviews and responses are disabled. Saved reviews remain readable.</p>{/if}
	{#if issue}<p role="alert" class="text-[#e7b24a]">{issue}</p>{/if}
	{#if record}
		{#if record.reason && (record.holds.length || record.eligible)}<p class="text-[#e7b24a]">{record.reason}</p>{/if}
		<ReviewFindings {experiment} {record} {enabled} disabled={blocked || !!edit} {choose} />
		{#if record.review}
			<ReviewHistory experimentId={record.experiment_id} version={record.version} {onDenied} />
		{/if}
	{:else if reading}
		<p role="status">Reading evidence checks…</p>
	{/if}
	{#if warning || success || uncertain}
		<div class="grid min-w-0 scroll-mt-20 gap-2" bind:this={feedback} tabindex="-1">
			{#if warning}<p role="alert" class="text-[#e7b24a]">{warning}</p>{/if}
			{#if success}<p role="status">{success}</p>{/if}
			{#if uncertain}
				<p role="alert" class="text-[#e7b24a]">Review receipt missing. This decision may already be recorded. Only retry the same request.</p>
				<span class="font-plex-mono text-xs">{uncertain.body.command_id}</span>
				<div class="flex flex-wrap gap-2">
					<button type="button" class="terminal-button" disabled={writing || locked || !!issue || (!enabled && !recovery(uncertain.body.action))}
						on:click={() => uncertain && void send(uncertain)}>Retry same review decision</button>
					<button type="button" class="terminal-button" disabled={writing}
						on:click={() => { cancelEdit(); void refresh(); }}>Stop retrying</button>
				</div>
			{/if}
		</div>
	{/if}
	<div class="flex flex-wrap items-center gap-2">
		{#if record && !edit && !uncertain}
			{#each actions as action}
				{#if permitted(record, action, enabled)}
					<button type="button" class="terminal-button min-h-10" disabled={blocked} on:click={() => choose(action)}>{reviewButtons[action]}</button>
				{/if}
			{/each}
		{/if}
		<button type="button" class="min-h-10 text-xs text-sc-accent underline" disabled={reading || writing}
			on:click={() => void refresh()}>Refresh review</button>
	</div>
	{#if record && edit}
		<ReviewEditor {experiment} {record} {edit} locked={blocked} onSubmit={prepare} onCancel={cancelEdit} />
	{/if}
</section>

{#if dialog}
	<DeskConfirmDialog spec={dialog} busy={writing} on:cancel={() => dialog = null} on:confirm={() => void dialog?.run()} />
{/if}
