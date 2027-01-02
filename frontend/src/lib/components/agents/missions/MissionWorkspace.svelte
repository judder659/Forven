<script lang="ts">
	import { goto } from '$app/navigation';
	import { onMount, tick } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import {
		commandResearchMission, createResearchMission, getMissionEvents, getResearchMission,
		type MissionAction, type MissionCapability, type MissionCommand, type MissionDraft, type MissionEvent,
		type ResearchMission,
	} from '$lib/api/researchMissions';
	import { createPoller } from '$lib/utils/polling';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import { accessDenied, changedMessage, conflictMessage, discoveriesHref, label, missionHref, readError, requestKey, stateStyle, subjectLabel, timestamp } from './display';
	import { buttons, commandReview } from './review';
	import MissionForm from './MissionForm.svelte';
	import MissionRecord from './MissionRecord.svelte';
	import PriorEvidence from './PriorEvidence.svelte';

	export let missionId: string | null;
	export let capability: MissionCapability;
	export let enabled: boolean;
	export let stale: boolean;
	export let onChanged: () => void;
	export let onDenied: () => void;

	const validLink = missionId === null || /^[A-Za-z0-9_-]{1,128}$/.test(missionId);
	const actions: MissionAction[] = ['start', 'pause', 'resume', 'handoff', 'edit', 'amend', 'close', 'cancel'];
	const startsWork = (action: MissionAction) => ['start', 'resume', 'edit', 'amend', 'handoff'].includes(action);

	let mission: ResearchMission | null = null;
	let events: MissionEvent[] = [];
	let cursor: string | null = null;
	let more = false;
	let revision = 0;
	let mounted = false;
	let reading = false;
	let readIssue = '';
	let eventIssue = '';
	let warning = '';
	let saved = '';
	let createdId = '';
	let discardedDraft = false;
	let checkingVersion = false;
	let form: MissionForm | undefined;
	let editing: Exclude<MissionAction, 'start' | 'resume' | 'pause'> | null = null;
	let review: { action: MissionAction; spec: ConfirmSpec } | null = null;
	let reservationId: string | undefined;
	let saving = false;
	let uncertain: MissionCommand | MissionDraft | null = null;
	let heading: HTMLHeadingElement;
	let reviewOwner: string | null = null;
	let refreshToken = 0;
	let reviewVersions: Record<string, number> | undefined;

	$: phase2 = enabled && capability.phase2_enabled === true;
	$: setting = mission?.subject === 'setting';
	$: latest = mission?.experiments.at(-1);
	$: inactiveStudy = !phase2 && (setting || mission?.schema_version === 2);
	$: rule = setting ? capability.settings_study : capability;
	$: portfolio = mission?.subject === 'portfolio';
	$: ruleChanged = mission && !portfolio && mission.rule_digest !== rule?.rule_digest;
	$: missingStrategy = mission?.strategy_missing_reason ?? mission?.experiments.flatMap(experiment => experiment.evidence)
		.find(item => item.kind === 'strategy' && item.reference === mission?.strategy_id && item.missing_reason)?.missing_reason;
	$: permitted = (mission?.allowed_actions ?? []).filter(action =>
		(!startsWork(action) || (enabled && !inactiveStudy && !ruleChanged && !mission?.deadline_elapsed))
		&& (action !== 'handoff' || (!setting && mission?.source === 'local' && !!mission.strategy_id && !mission.handoff)));
	$: writeBlocked = !!readIssue || stale || checkingVersion || saving || !!uncertain;
	$: locked = writeBlocked || !!reviewOwner;
	$: if (!saving && ((editing && !permitted.includes(editing)) || (review && !permitted.includes(review.action)))) {
		endEdit();
		warning = 'That action is no longer available. Review the mission before continuing.';
	}
	$: if (!saving && stale && review) review = null;

	export function hasChanges() {
		return !createdId && !!(saving || uncertain || review || reviewOwner || form?.hasChanges());
	}

	export function refreshReviews(fromHistory = false) {
		// Earlier APIs only expose a marker in the mission list. On newer
		// ones the selected mission's own cursor covers every review change.
		if (fromHistory && reviewVersions !== undefined) return;
		if (mounted && mission && !editing && !readIssue && !hasChanges()) refreshToken++;
	}

	function onReviewActivity(id: string, active: boolean) {
		if (active) reviewOwner = id;
		else if (reviewOwner === id) reviewOwner = null;
	}

	function endEdit() {
		review = null;
		editing = null;
		reservationId = undefined;
	}

	function accept(latest: ResearchMission) {
		if (latest.id !== missionId || (mission && latest.version < mission.version)) {
			throw new Error('Unexpected mission response.');
		}
		if (mission && latest.version !== mission.version) {
			refreshToken++;
			if (editing || review) {
				endEdit();
				warning = changedMessage;
			}
			onChanged();
		}
		mission = latest;
		checkingVersion = false;
		readIssue = '';
	}

	async function readMission(id: string, request: number) {
		try {
			const latest = await getResearchMission(id);
			if (request === revision) accept(latest);
		} catch (error) {
			if (request !== revision) return;
			if (accessDenied(error)) {
				revision++;
				return onDenied();
			}
			if (error instanceof ApiError && error.status === 404) {
				mission = null;
				events = [];
				cursor = null;
			}
			review = null;
			readIssue = readError(error);
		}
	}

	// Check the event stream while visible. Worker activity can settle usage or
	// acknowledge a stop without a new operator version. Never replay a POST.
	export async function refresh(force = true) {
		if (!mounted || !validLink || !missionId || saving || (reading && !force)) return;
		const request = ++revision;
		if (force && mission) refreshToken++;
		reading = true;
		try {
			const due = mission && !mission.deadline_elapsed && mission.allowed_actions.some(startsWork)
				&& Date.parse(mission.limits.deadline) <= Date.now();
			// A passive observation matures or expires without a worker event.
			const passive = portfolio && (mission?.state === 'draft' || mission?.state === 'active');
			if (force || !mission || readIssue || checkingVersion || due || passive) await readMission(missionId, request);
			if (request !== revision || !mission || readIssue) return;
			const next = await getMissionEvents(missionId, cursor);
			if (request !== revision) return;
			const newEvents = next.items.filter(item => item.sequence > (events[0]?.sequence ?? 0));
			if (newEvents.length) events = [...newEvents.reverse(), ...events];
			cursor = next.next_cursor ?? cursor;
			more = next.has_more;
			reviewVersions = next.review_versions;
			eventIssue = '';
			if (newEvents.length || next.version > mission.version) await readMission(missionId, request);
		} catch (error) {
			if (request !== revision) return;
			if (accessDenied(error)) return onDenied();
			eventIssue = 'Timeline updates are unavailable. Retry to catch up from the last event.';
		} finally {
			if (request === revision) reading = false;
		}
	}

	onMount(() => {
		mounted = true;
		const poller = createPoller(() => refresh(false), 8_000, false);
		if (missionId && validLink) {
			void refresh();
			poller.start();
		}
		return () => {
			mounted = false;
			revision++;
			poller.stop();
		};
	});

	function choose(action: MissionAction, id?: string) {
		if (!mission || locked || editing || review || !permitted.includes(action)) return;
		warning = saved = '';
		if (action === 'start' || action === 'pause' || action === 'resume') {
			prepare({ action, expected_version: mission.version, command_id: requestKey() });
		} else {
			editing = action;
			reservationId = id;
		}
	}

	function prepare(body: MissionDraft | MissionCommand) {
		if (locked || review) return;
		warning = saved = '';
		if ('submission_id' in body) void send(body);
		else if (mission) review = { action: body.action, spec: commandReview(mission, capability, body, () => send(body)) };
	}

	async function send(body: MissionCommand | MissionDraft) {
		const isCommand = 'command_id' in body;
		if (saving || stale || readIssue || checkingVersion || reviewOwner || (uncertain && body !== uncertain)) return;
		if (!uncertain && isCommand && (!permitted.includes(body.action) || body.expected_version !== mission?.version)) {
			endEdit();
			warning = changedMessage;
			await refresh();
			return;
		}
		if (!enabled && (!isCommand || startsWork(body.action))) return;
		if (isCommand ? inactiveStudy && startsWork(body.action) : !phase2 && body.subject === 'setting') return;
		revision++;
		reading = false;
		saving = true;
		warning = saved = '';
		let receipt: ResearchMission;
		try {
			receipt = isCommand
				? await commandResearchMission(missionId!, body)
				: await createResearchMission(body);
			if (!receipt?.id || (isCommand && receipt.id !== missionId)) throw new Error('Missing receipt');
		} catch (error) {
			if (!mounted) return;
			if (accessDenied(error)) {
				mounted = false;
				return onDenied();
			}
			uncertain = null;
			if (error instanceof ApiError && error.status === 409) {
				endEdit();
				checkingVersion = isCommand;
				warning = isCommand ? conflictMessage(error, missionId!, body) : 'The draft could not be saved. Review the current rule and limits.';
			} else if (error instanceof ApiError && [400, 404, 422].includes(error.status)) {
				warning = !isCommand && body.strategy_id
					? 'Check the registered strategy, its original developer task and the matching local comparison.'
					: 'This request was declined. Check the source, limits, deadline and current state.';
			} else {
				// Only the operator can replay this exact key, revision and body.
				uncertain = body;
			}
			onChanged();
			return;
		} finally {
			saving = false;
			review = null;
			if (mounted && isCommand) void refresh();
		}
		if (!mounted) return;
		uncertain = null;
		endEdit();
		if (isCommand) {
			// A repeated command returns its original receipt, which may predate
			// the current view. Keep the newest version while refreshing.
			if (!mission || receipt.version >= mission.version) accept(receipt);
			saved = `${buttons[body.action]} recorded at version ${receipt.version}.`;
			await tick();
			heading?.focus();
		} else {
			createdId = receipt.id;
			onChanged();
			await goto(missionHref(createdId)).catch(() => { /* The saved draft link remains usable. */ });
		}
	}

	function dismissUncertainty() {
		discardedDraft = missionId === null;
		uncertain = null;
		endEdit();
		warning = 'Check the saved missions and timeline before making a new request.';
		void refresh();
		onChanged();
	}
</script>

<svelte:window on:online={() => void refresh()} />

{#if readIssue}
	<div role="alert" class="rounded-md border border-[#e7b24a]/40 px-3 py-2 text-[#e7b24a]">
		{readIssue}{mission ? ' Showing the last saved view.' : ''}
		<button type="button" class="underline" disabled={reading} on:click={() => void refresh()}>Retry mission</button>
	</div>
{/if}
{#if !validLink}
	<p role="alert">Invalid mission link. Choose a saved mission.</p>
{:else if mission}
	<section class="terminal-card grid min-w-0 gap-3 p-4" aria-label="Mission details">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<span class="rounded-full border px-2 py-px text-xs {stateStyle(mission.state)}">{label(mission.state)}</span>
			<span class="text-xs text-sc-ink3">{subjectLabel(mission)}{#if !setting && !portfolio} · {mission.market} · {mission.timeframe}{/if} · Version {mission.version}</span>
		</div>
		<h3 class="text-[17px] font-semibold text-sc-ink" tabindex="-1" bind:this={heading}>{mission.objective}</h3>
		<p class="font-plex-mono text-[11px] text-sc-ink3">{mission.id}</p>
		{#if mission.initiator}
			<p>{label(mission.initiator)} research · The original grant limits this mission.</p>
		{/if}
		{#if setting}
			<p>Ideas in progress at once{#if mission.study} · {mission.study.baseline} (control) → {mission.study.variant} (trial){/if}. This simulated replay leaves your profile unchanged.</p>
		{/if}
		{#if portfolio && mission.proposal_id && mission.proposal_version}
			<p>The prediction uses the first seven complete UTC days after start. This mission reads paper records only.</p>
			<a class="justify-self-start text-sc-accent underline" href={'/agents?tab=discoveries&paper=1&proposal=' + encodeURIComponent(mission.proposal_id) + '&version=' + mission.proposal_version}>View paper proposal</a>
		{:else if !mission.experiments.length && !ruleChanged && rule}
			<div class="grid gap-1 border-l-2 border-sc-accent pl-3">
				<p>Claim · {rule.claim}</p>
				<p>Control · {rule.control}</p>
			</div>
		{/if}
		{#if mission.handoff}
			<div class="grid min-w-0 gap-1 rounded-md border border-sc-line2 p-3">
				<h4 class="text-sm font-semibold text-sc-ink">Accepted for validation</h4>
				<p>The request entered the validation queue at {timestamp(mission.handoff.accepted_at)}. Check the independent workflow for its outcome.</p>
				<p>Strategy ·
					{#if missingStrategy}
						{mission.handoff.strategy_id} · {missingStrategy}
					{:else}
						<a class="text-sc-accent underline" href={'/lab/strategy/' + encodeURIComponent(mission.handoff.strategy_id)}>{mission.handoff.strategy_id}</a>
					{/if}
				</p>
				<p class="font-plex-mono text-xs">Workflow · {mission.handoff.workflow_id}</p>
				<p class="font-plex-mono text-xs">Report · {mission.handoff.report_id}</p>
			</div>
		{:else if mission.strategy_id && missingStrategy}
			<p>Original candidate · {mission.strategy_id} · {missingStrategy}</p>
		{:else if mission.strategy_id}
			<p>Registered candidate · <a class="text-sc-accent underline" href={'/lab/strategy/' + encodeURIComponent(mission.strategy_id)}>{mission.strategy_id}</a>. Validation requires a separate decision.</p>
		{/if}
		{#if mission.summary}<p class="text-sc-ink">{mission.summary}</p>{/if}
		{#if mission.experiments.some(e => e.schema_version === 2 && e.state === 'closed' && e.report)}
			<a class="justify-self-start text-sc-accent underline" href={discoveriesHref(mission.id)}>View in Discoveries</a>
			{#if phase2 && !stale && !readIssue && latest?.schema_version === 2 && latest.state === 'closed' && latest.report}
				{#key [latest.id, mission.version, refreshToken, reviewVersions?.[latest.id]].join('/')}
					<PriorEvidence missionId={mission.id} experimentId={latest.id} {onDenied} />
				{/key}
			{/if}
		{/if}
		{#if mission.deadline_elapsed}<p class="text-[#e7b24a]">Deadline reached. This mission cannot start another comparison.</p>{/if}
		{#if mission.stop_reason}<p>Stopped · {mission.stop_reason}</p>{/if}
		{#if mission.reason && mission.reason !== mission.stop_reason}<p>{mission.reason}</p>{/if}
		{#if mission.pending_stops > 0}<p class="text-[#e7b24a]">Stops awaiting confirmation · {mission.pending_stops}</p>{/if}
		{#if mission.next_action}<p><span class="font-medium text-sc-ink">Next step</span> · {mission.next_action}</p>{/if}
		{#if setting && !phase2}
			<p class="text-[#e7b24a]">Settings replays are disabled. Saved evidence is still available.</p>
		{:else if ruleChanged}
			<p class="text-[#e7b24a]">The saved rule differs from this profile’s rule. Review the original evidence before planning another mission.</p>
		{/if}
		{#if !editing && permitted.length}
			<div class="flex flex-wrap gap-2">
				{#each actions.filter(action => permitted.includes(action)) as action}
					<button type="button" class="min-h-10 {action === 'cancel' ? 'terminal-button-danger' : ['start', 'resume', 'handoff'].includes(action) ? 'terminal-button-primary' : 'terminal-button'}"
						disabled={locked} on:click={() => choose(action)}>{action === 'amend' && (mission.state === 'paused' || mission.state === 'blocked') ? 'Change limits or question' : buttons[action]}</button>
				{/each}
			</div>
		{/if}
	</section>
{:else if missionId && !readIssue}
	<p role="status">Loading the selected mission…</p>
{/if}

{#if warning}<p role="alert" class="text-[#e7b24a]">{warning}</p>{/if}
{#if saved}<p role="status" class="text-sc-ink2">{saved}</p>{/if}
{#if uncertain}
	<div role="alert" class="grid gap-2 rounded-md border border-[#e7b24a]/40 p-3">
		<p class="text-[#e7b24a]">Receipt missing. The request may have succeeded. Retry only with the same request ID.</p>
		<span class="font-plex-mono text-xs">{'command_id' in uncertain ? uncertain.command_id : uncertain.submission_id}</span>
		<div class="flex flex-wrap gap-2">
			<button type="button" class="terminal-button" on:click={() => uncertain && void send(uncertain)}
				disabled={saving || stale || !!readIssue || (!enabled && (!('action' in uncertain) || startsWork(uncertain.action)))
					|| ('action' in uncertain ? inactiveStudy && startsWork(uncertain.action) : !phase2 && uncertain.subject === 'setting')}>
				Retry same request
			</button>
			<button type="button" class="terminal-button" disabled={saving} on:click={dismissUncertainty}>Stop retrying and review</button>
		</div>
	</div>
{/if}
{#if createdId}
	<p role="status">Draft saved. <a class="text-sc-accent underline" href={missionHref(createdId)}>Open mission</a></p>
{:else if discardedDraft && enabled}
	<button type="button" class="terminal-button justify-self-start" on:click={() => { discardedDraft = false; warning = ''; }}>Start a new draft</button>
{:else if (missionId === null && (enabled || form?.hasChanges())) || (mission && editing && permitted.includes(editing))}
	{#if missionId === null && !enabled}
		<p role="status">Your unsaved draft stays in this tab. Saving is disabled until missions are enabled again.</p>
	{/if}
	<MissionForm bind:this={form} {capability} {mission} {reservationId} disabled={locked || (missionId === null && !enabled)}
		action={editing ?? 'create'} onSubmit={prepare} onCancel={endEdit} />
{/if}

{#if mission}
	<MissionRecord {mission} {onDenied} fixtureTokens={capability.fixture_tokens}
			{refreshToken} {reviewVersions} {reviewOwner} {onReviewActivity} reviewEnabled={phase2} reviewLocked={writeBlocked || !!editing || !!review}
		canReconcile={!locked && !editing && permitted.includes('reconcile')} onReconcile={id => choose('reconcile', id)} />
	<section class="terminal-card min-w-0 px-4 py-3" aria-label="Mission timeline">
		<h4 class="text-[14px] font-semibold text-sc-ink">Timeline</h4>
		{#if eventIssue}
			<p role="alert" class="mt-2 text-[#e7b24a]">
				{eventIssue}
				<button type="button" class="underline" disabled={reading} on:click={() => void refresh()}>Retry timeline</button>
			</p>
		{/if}
		<ol class="mt-1 divide-y divide-sc-line">
			{#each events as event (event.sequence)}
				<li class="grid items-baseline gap-x-4 gap-y-1 py-2 text-xs sm:grid-cols-[minmax(0,1fr)_auto]">
					<div>
						<p class="font-medium text-sc-ink">{label(event.action)} · {event.actor}{#if event.version} · v{event.version}{/if}</p>
						<p>{#if event.from_state}{label(event.from_state)} → {/if}{label(event.to_state)}</p>
						{#if event.reason}<p>{event.reason}</p>{/if}
					</div>
					<time datetime={event.created_at} class="text-sc-ink3">#{event.sequence} · {timestamp(event.created_at)}</time>
				</li>
			{:else}
				{#if !eventIssue}<li class="mt-2">{reading ? 'Reading history…' : 'No recorded events.'}</li>{/if}
			{/each}
		</ol>
		{#if more}<button type="button" class="terminal-button" disabled={reading} on:click={() => void refresh()}>Load next events</button>{/if}
	</section>
{/if}

{#if review}
	<DeskConfirmDialog spec={review.spec} busy={saving} on:cancel={() => review = null} on:confirm={() => void review?.spec.run()} />
{/if}
