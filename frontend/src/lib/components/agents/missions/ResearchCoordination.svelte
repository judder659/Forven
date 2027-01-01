<script lang="ts">
	import { onMount, tick } from 'svelte';
	import { ApiError, asRecord } from '$lib/api/core';
	import {
		answerResearchDecision, bindResearchWorker, changeResearchPolicy, checkResearchWork, getResearchPolicy, getResearchPolicyStatus,
		submitResearchCandidate, type ResearchCandidate, type PolicyChange, type ResearchDecision, type ResearchPolicy, type ResearchReport, type WorkerCandidate,
	} from '$lib/api/researchPolicy';
	import { createPoller } from '$lib/utils/polling';
	import DeskConfirmDialog, { type ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
	import { accessDenied, count, label, missionHref, money, timestamp } from './display';
	import ResearchGrantForm from './ResearchGrantForm.svelte';
	import ResearchDecisionCard from './ResearchDecisionCard.svelte';
	import ResearchSummary from './ResearchSummary.svelte';

	export let onDenied: () => void;
	export let onChanged: () => void = () => {};
	export let decisionsOnly = false;

	let expanded = decisionsOnly;
	let editing = false;
	let reading = false;
	type WriteKind = 'policy' | 'work' | 'stop';
	let writing: WriteKind | null = null;
	let writeRevision = 0;
	let revision = 0;
	let reportRevision = 0;
	let report: ResearchReport | null = null;
	let emergencyPolicy: ResearchPolicy | null = null;
	let dialog: ConfirmSpec | null = null;
	let cursors: (string | null)[] = [null];
	let failure = '';
	let message = '';
	let notice: HTMLElement;
	$: disabled = reading || !!writing;
	$: policy = report?.policy ?? emergencyPolicy;
	$: active = policy?.effective_mode === 'assisted' || policy?.effective_mode === 'autonomous';

	export function hasChanges() {
		return editing || !!writing || !!dialog;
	}

	function clear() {
		revision++;
		reading = editing = false;
		report = dialog = emergencyPolicy = null;
		failure = message = '';
		cursors = [null];
	}

	function toggle() {
		if (writing) return;
		expanded = !expanded;
		if (expanded) void refresh();
		else clear();
	}

	export async function refresh(next = cursors) {
		if (!expanded || reading || writing || document.hidden) return;
		dialog = null;
		const request = ++revision;
		reading = true;
		let statusRead: Promise<void> | undefined;
		let verified = false;
		async function readStatus() {
			try {
				const current = await getResearchPolicyStatus();
				if (request !== revision || !reading || document.hidden || report) return;
				if (Number.isSafeInteger(current?.version) && current.effective_mode) {
					emergencyPolicy = current;
					verified = true;
				}
			} catch (error) {
				if (request === revision && reading && accessDenied(error)) {
					clear();
					onDenied();
				}
			}
		}
		// The first weekly read can be slow. Only the lightweight policy is needed to stop.
		const timer = !report && !emergencyPolicy && !decisionsOnly ? setTimeout(() => {
			if (request === revision && reading) statusRead ??= readStatus();
		}, 300) : undefined;
		try {
			const data = await getResearchPolicy(next.at(-1));
			if (request !== revision || document.hidden) return;
			if (!data?.policy || !Array.isArray(data.items) || !data.week) throw new Error();
			if (editing && report?.policy.version !== data.policy.version) {
				editing = false;
				message = 'The policy changed. Review its current limits before editing.';
			}
			emergencyPolicy = null;
			report = data;
			reportRevision = request;
			cursors = next;
			failure = '';
		} catch (error) {
			if (request !== revision) return;
			emergencyPolicy = report?.policy ?? emergencyPolicy;
			report = null;
			editing = false;
			if (accessDenied(error)) {
				clear();
				return onDenied();
			}
			failure = 'Research coordination is unavailable. Check the paper profile and refresh.';
			if (emergencyPolicy) failure += ' Showing the last verified policy.';
			await (statusRead ??= readStatus());
			if (request === revision && verified) failure = 'The report is unavailable. Only the current policy could be verified.';
		} finally {
			clearTimeout(timer);
			if (request === revision) reading = false;
		}
	}

	async function submit(operation: () => Promise<string>, kind: WriteKind = 'policy') {
		if (!expanded || document.hidden) return;
		if (kind === 'stop') {
			if (!(report?.policy ?? emergencyPolicy)?.grant || (writing && writing !== 'work')) return;
		} else if (!report || reading || writing) return;
		// Stop supersedes a slow report, check or decision. The older request can
		// still finish on the server, but only the latest write owns the readback.
		const writer = ++writeRevision;
		const request = ++revision;
		reading = false;
		writing = kind;
		if (kind === 'work') {
			dialog = null;
			void tick().then(() => { if (request === revision && writing === 'work') notice?.focus(); });
		}
		message = '';
		try {
			const outcome = await operation();
			if (request !== revision) return;
			message = outcome;
		} catch (error) {
			if (request !== revision) return;
			if (accessDenied(error)) {
				expanded = false;
				clear();
				return onDenied();
			}
			message = error instanceof ApiError && [409, 422].includes(error.status)
				? 'The request was declined. Review the evidence, expiry and current limits before deciding again.'
				: 'Result unconfirmed. Check saved decisions before retrying.';
		} finally {
			if (writer === writeRevision) {
				writing = null;
				dialog = null;
				if (expanded && !document.hidden && request === revision) {
					editing = false;
					emergencyPolicy = kind === 'work' ? report?.policy ?? null : null;
					report = null;
					await refresh([null]);
					if (writer === writeRevision) {
						onChanged();
						await tick();
						notice?.focus();
					}
				} else if (request !== revision && expanded && !document.hidden && !report && !emergencyPolicy) {
					await refresh([null]);
				}
			}
		}
	}

	function save(change: PolicyChange) {
		return submit(async () => {
			const current = await changeResearchPolicy(change);
			return 'Saved ' + label(current.mode) + ' research · Policy v' + current.version;
		}, change.mode === 'stopped' ? 'stop' : 'policy');
	}

	function reviewGrant(change: PolicyChange) {
		const grant = change.grant;
		dialog = {
			title: label(change.mode) + ' research', cta: grant ? 'Confirm grant' : 'Confirm change',
			warn: 'This replaces the current grant. Queued work loses permission. Running work must stop at its next check. Unrelated schedules continue.',
			rows: grant ? [
				['Starts', change.mode === 'assisted' ? 'After your acceptance' : 'Automatically within this grant'],
				['Scope', grant.scopes.map(label).join(' · ')], ['Expires', timestamp(grant.expires_at)],
				['Experiments', grant.max_experiments + ' total · ' + grant.concurrency + ' at once'],
				['Tokens', count(grant.daily_tokens) + ' per day · ' + count(grant.weekly_tokens) + ' per week'],
				['Maximum cost', '$0 · Local only'], ['Trading authority', 'None'],
			] : [['Work', 'Operator requests only'], ['Policy', 'Replace v' + change.expected_version]],
			run: () => save(change),
		};
	}

	function check(p: ResearchPolicy) {
		dialog = {
			title: 'Check for research work', cta: 'Confirm check',
			warn: p.mode === 'autonomous' ? 'This may start one eligible mission immediately.' : 'You must accept a proposal before it can start.',
			rows: [['Policy', label(p.mode) + ' · v' + p.version], ['Maximum cost', '$0 · Offline only'],
				['Expires', timestamp(p.grant?.expires_at ?? null)]],
			run: () => submit(async () => {
				try {
					return (await checkResearchWork(p.version)).reason;
				} catch (error) {
					if (error instanceof ApiError && !accessDenied(error)) {
						const detail = asRecord(asRecord(error.payload)?.detail);
						const status = asRecord(detail?.current);
						if (status?.paper_scan_saved === true && status.selection_completed === false) {
							return 'The paper scan was saved. Selection did not finish. Review the saved evidence before retrying.';
						}
					}
					throw error;
				}
			}, 'work'),
		};
	}

	function reviewDecision(item: ResearchDecision, accept: boolean) {
		const { plan } = item;
		dialog = {
			title: (accept ? 'Accept' : 'Decline') + ' · ' + plan.title,
			warn: accept ? 'Acceptance allows one admission attempt. A hold may prevent it from starting. No settings or trading permissions change.'
				: 'Declining ends this version. Other work may continue.',
			rows: [
				['Decision', item.id + ' · v' + item.version], ['Evidence', item.evidence_digest],
				['Policy', 'Assisted · v' + item.policy_version], ['Worker', plan.worker.agent_id],
				['Expires', timestamp(item.expires_at)], ['Ceiling', money(plan.max_microusd) + ' · ' + count(plan.max_tokens) + ' tokens'],
				['Stop', plan.stop],
			],
			cta: accept ? 'Confirm acceptance' : 'Confirm decline',
			run: () => submit(async () => {
				const result = await answerResearchDecision(item.id, {
					action: accept ? 'accept' : 'reject', expected_version: item.version,
					policy_version: item.policy_version, evidence_digest: item.evidence_digest,
				});
				return (accept ? 'Accepted' : 'Declined') + ' · ' + label(result.state) + ' · ' + result.reason;
			}, 'work'),
		};
	}

	function reviewCandidate(item: ResearchDecision, candidate: ResearchCandidate) {
		if (disabled || decisionsOnly || !candidate.can_submit || candidate.hold || candidate.task_id !== null) return;
		dialog = {
			title: 'Review developer task', cta: 'Queue developer task',
			warn: 'This queues a strategy idea under the normal developer budget. It may use paid model calls. It cannot approve a strategy or place a trade.',
			rows: [
				['Candidate', candidate.title], ['Control', candidate.control], ['Reject if', candidate.disproof],
				['Evidence cutoff', timestamp(candidate.cutoff)], ['Candidate digest', candidate.digest],
			],
			run: () => submit(async () => {
				const result = await submitResearchCandidate(item.id, candidate.digest);
				return (result.disposition === 'reused' ? 'Found existing' : 'Queued') + ' developer task #' + result.task_id + '. Validation is pending.';
			}, 'work'),
		};
	}

	function reviewWorker(worker: WorkerCandidate, enabled: boolean, preference: number) {
		const identity = worker.identity;
		if (!identity || disabled) return;
		dialog = {
			title: 'Change local evidence assignment', cta: 'Confirm assignment',
			warn: 'Changing a binding can stop work that relied on it. No tool, model or review permission is granted.',
			rows: [['Worker', worker.agent_id], ['Identity', identity], ['Local evidence', enabled ? 'Allowed' : 'Disabled'],
				['Preference', String(preference)], ['Cost', '$0']],
			run: () => submit(async () => {
				await bindResearchWorker(worker.agent_id, { identity, enabled, preference, expected_version: worker.binding_version });
				return 'Updated the local evidence assignment for ' + worker.agent_id + '.';
			}),
		};
	}

	onMount(() => {
		const poller = createPoller(async () => {
			if (!hasChanges()) await refresh();
		}, 30_000);
		poller.start();
		return () => {
			expanded = false;
			clear();
			poller.stop();
		};
	});
</script>

<svelte:document on:visibilitychange={() => { if (document.hidden) clear(); }} />
<svelte:window on:focus={() => { if (!editing) void refresh(); }} />

<section class="terminal-card min-w-0 text-[13px] leading-relaxed text-sc-ink2 [overflow-wrap:anywhere]" aria-label={decisionsOnly ? 'Research decisions' : 'Research coordination'}>
	{#if decisionsOnly}
		<header class="flex flex-wrap justify-between gap-2 p-3">
			<h2 class="font-semibold text-sc-ink">Research decisions</h2>
			<a class="text-sc-accent underline" href={missionHref()}>Research policy and reports</a>
		</header>
	{:else}
		<button class="flex w-full flex-wrap items-center gap-x-3 gap-y-1 p-3 text-left hover:bg-sc-hover" type="button"
			aria-label="Research coordination" aria-expanded={expanded} disabled={!!writing} on:click={toggle}>
			<span class="font-semibold text-sc-ink">Research coordination</span>
			<span class="text-xs text-sc-ink3">Paper rehearsal · Offline only</span>
			<span class="ml-auto text-sc-accent">{expanded ? 'Hide' : 'Policy and reports'}</span>
		</button>
	{/if}
	{#if expanded}
		<div class="grid min-w-0 gap-3 border-t border-sc-line p-3">
			<div class="flex flex-wrap items-center gap-2">
				{#if policy}
					<span class="mr-auto font-semibold text-sc-ink">{label(policy.effective_mode)} research · v{policy.version}</span>
					{#if policy.grant && (!decisionsOnly || writing === 'work')}
						<button class="terminal-button text-[#e7b24a]" type="button" disabled={!!writing && writing !== 'work'}
							on:click={() => policy && save({ mode: 'stopped', expected_version: policy.version, grant: null })}>Stop research</button>
					{/if}
				{/if}
				<button type="button" class="terminal-button" {disabled} on:click={() => void refresh()}>Refresh research</button>
			</div>
			{#if failure}<p role="alert" class="text-[#e7b24a]">{failure}</p>{/if}
			{#if message || disabled}
				<p role="status" tabindex="-1" bind:this={notice}>{writing === 'stop' ? 'Stopping research…' : writing ? 'Saving research decision…' : reading ? 'Reading research policy…' : message}</p>
			{/if}
			{#if report && policy}
				{#if policy.reason}<p class="text-[#e7b24a]">Saved mode · {label(policy.mode)}. {policy.reason}</p>{/if}
				{#if !decisionsOnly}
					<p>System · {label(policy.system_mode)}. Creation owner · {label(policy.legacy.owner)} ({policy.legacy.enabled === null ? 'unknown' : policy.legacy.enabled ? 'enabled' : 'disabled'}). {policy.coordinator === 'runtime' ? 'The local runtime checks for research work.' : 'A separate process runs queued comparisons.'}</p>
					{#if policy.grant}
						{#if policy.grant.scopes.length === 1 && policy.grant.scopes[0] === 'research'}
							<p>Choose a specific study to start work. General research permission alone has no runnable comparison.</p>
						{/if}
						<p>{policy.grant.scopes.map(label).join(' · ')} · Expires {timestamp(policy.grant.expires_at)}.
							{count(policy.used_experiments)} of {count(policy.grant.max_experiments)} experiments used · {count(policy.active_experiments)} active · {count(policy.grant.concurrency)} slots.
							Token limits · {count(policy.grant.daily_tokens)} daily / {count(policy.grant.weekly_tokens)} weekly.
							Spend limits · {money(policy.grant.daily_microusd)} daily / {money(policy.grant.weekly_microusd)} weekly.
							Stopping ends this grant. Running tasks must acknowledge the stop before releasing their slot.</p>
						{#if report.allowance?.committed}
							{@const committed = report.allowance.committed}
							<p>Mission ceilings committed across grants · Today {count(committed.daily_tokens)} tokens
								(reset {timestamp(committed.daily_reset_at)}) · This week {count(committed.weekly_tokens)} tokens
								(reset {timestamp(committed.weekly_reset_at)}).
								Each admission counts even if stopped before a call. Active missions carry over at reset.
								See settled usage below for actual costs.</p>
						{/if}
						{#if report.allowance?.remaining}
							{@const left = report.allowance.remaining}
							<p>Remaining after reservations · Today {count(left.daily_tokens)} tokens and {money(left.daily_microusd)}.
								This week {count(left.weekly_tokens)} tokens and {money(left.weekly_microusd)}. Resets follow UTC.</p>
						{:else if report.allowance?.hold}
							<p class="text-[#e7b24a]">Remaining allowance unavailable. {report.allowance.hold}</p>
						{/if}
					{:else if policy.system_hold}
						<p>{policy.system_hold}</p>
					{/if}
					{#if editing}
						<ResearchGrantForm {policy} {disabled} review={reviewGrant} cancel={() => editing = false} />
					{:else}
						<div class="flex flex-wrap gap-2">
							<button class="terminal-button" type="button" {disabled} on:click={() => editing = true}>Edit research policy</button>
							{#if active}<button class="terminal-button" type="button" {disabled} on:click={() => policy && check(policy)}>Check for work</button>{/if}
						</div>
					{/if}
					<ResearchSummary {report} disabled={disabled || editing} {reviewWorker} />
					<h3 class="font-semibold text-sc-ink">Research decisions</h3>
				{/if}
				{#each report.items.filter(item => !decisionsOnly || item.state === 'pending') as item (item.id)}
					<ResearchDecisionCard {item} {reportRevision} {reviewDecision} {reviewCandidate} {onDenied} disabled={disabled || editing}
						current={policy.effective_mode === 'assisted' && policy.version === item.policy_version} />
				{:else}
					<p>{decisionsOnly ? 'No research requests on this page.' : 'No saved research decisions.'}</p>
				{/each}
				{#if report.next_cursor || cursors.length > 1}
					<div class="flex flex-wrap gap-2">
						<button type="button" class="terminal-button" disabled={disabled || cursors.length < 2} on:click={() => void refresh(cursors.slice(0,-1))}>Newer decisions</button>
						<button type="button" class="terminal-button" disabled={disabled || !report.next_cursor} on:click={() => report?.next_cursor && void refresh([...cursors, report.next_cursor])}>Older decisions</button>
					</div>
				{/if}
			{/if}
		</div>
	{/if}
</section>
{#if dialog}
	<DeskConfirmDialog spec={dialog} busy={!!writing} on:cancel={() => dialog = null} on:confirm={() => void dialog?.run()} />
{/if}
