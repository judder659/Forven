<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getResearchDecision, type DecisionDetail, type ResearchCandidate, type ResearchDecision } from '$lib/api/researchPolicy';
	import { recallTarget, taskHref } from '$lib/utils/navigationLinks';
	import { accessDenied, count, label, missionHref, money, timestamp } from './display';

	export let item: ResearchDecision;
	export let reportRevision: number;
	export let disabled: boolean;
	export let current: boolean;
	export let onDenied: () => void;
	export let reviewDecision: (item: ResearchDecision, accept: boolean) => void;
	export let reviewCandidate: (item: ResearchDecision, candidate: ResearchCandidate) => void;

	let detail: DecisionDetail | null = null;
	let expanded = false;
	let reading = false;
	let problem: { snapshot: number; message: string } | null = null;
	let alive = true;
	$: plan = item.plan;
	$: brain = recallTarget('decisions', String(item.brain_id));
	$: failure = problem?.snapshot === reportRevision ? problem.message : '';

	// A current setting or receipt can change without advancing the decision version.
	$: if (expanded) void readDetail(reportRevision);

	async function readDetail(snapshot: number) {
		detail = null;
		reading = true;
		problem = null;
		try {
			const result = await getResearchDecision(item.id);
			if (!alive || snapshot !== reportRevision) return;
			if (result.id !== item.id || item.version !== result.version || result.state !== item.state ||
				result.mission_id !== item.mission_id || result.evidence_digest !== item.evidence_digest ||
				result.actionable !== item.actionable || result.declinable !== item.declinable ||
				result.receipt_hold !== item.receipt_hold || result.outcome !== item.outcome || result.policy_version !== item.policy_version) {
				problem = { snapshot, message: 'The decision changed. Refresh research before continuing.' };
			} else detail = result;
		} catch (error) {
			if (!alive || snapshot !== reportRevision) return;
			if (accessDenied(error)) return onDenied();
			problem = { snapshot, message: 'Could not verify decision history. Refresh research before continuing.' };
		} finally {
			if (alive && snapshot === reportRevision) reading = false;
		}
	}
	onDestroy(() => { alive = false; });
</script>

<article class="grid min-w-0 gap-2 rounded-md border border-sc-line2 p-3">
	<header class="flex flex-wrap items-baseline justify-between gap-2">
		<h4 class="font-semibold text-sc-ink">{plan.title}</h4>
		<span class="text-xs text-sc-ink3">{label(item.mode)} · {label(item.state)} · v{item.version}</span>
	</header>
	<p>{plan.question}</p>
	<p><strong>Control</strong> · {plan.control}</p>
	<p>{plan.reason} Alternative · {plan.alternative}</p>
	<p>{plan.stop}</p>
	<p class="text-xs text-sc-ink3">Worker · {plan.worker.agent_id} · Maximum {money(plan.max_microusd)} and {count(plan.max_tokens)} tokens.
		Source v{item.source_version} · {timestamp(item.source_at)} · Decision expires {timestamp(item.expires_at)}</p>
	{#if item.scope === 'queue_replay'}
		<p>Simulated limit · 2 → 4. A larger queue may increase waiting time. No setting changed.</p>
	{/if}
	<p class={item.state === 'held' || (item.state === 'pending' && !item.actionable) ? 'text-[#e7b24a]' : 'text-sc-ink'}>
		{#if item.state === 'held'}Accepted, then held. {/if}{item.reason}
		{#if item.outcome} · {label(item.outcome)}{/if}
	</p>
	{#if item.alternatives}
		{@const analysis = item.alternatives}
		<details class="min-w-0 text-xs text-sc-ink2">
			<summary class="cursor-pointer font-medium text-sc-ink">{analysis.conclusion}</summary>
			<p class="my-2">{analysis.assumptions} {analysis.limit}</p>
			<p>Net change versus keeping all strategies, in percentage points. Weeks end {analysis.windows.map(w => w.end.slice(0, 10)).join(', ')} UTC.</p>
			{#each analysis.options as option}
				<div class="mt-2 border-t border-sc-line pt-2">
					<p class="font-medium text-sc-ink">Without {option.remove.join(' and ')} · {option.deltas.map(n => (n * 100).toFixed(2)).join(' / ')}</p>
					<p>Lowest change with one day omitted · {(option.minimum_without_one_day * 100).toFixed(2)} pp.
						Largest drawdown change · {(option.drawdown_change_max * 100).toFixed(2)} pp.
						Coverage lost · {option.lost_coverage.join(', ') || 'None'}.</p>
					{#if option.review}<p>Candidate for independent review</p>{/if}
				</div>
			{/each}
		</details>
	{/if}
	{#if item.receipt_hold}<p class="text-[#e7b24a]">Usage is unavailable until the original receipts are reconciled.</p>{/if}
	<div class="flex flex-wrap items-center gap-3">
		{#if current && !item.receipt_hold && item.mode === 'assisted' && item.state === 'pending'}
			{#if item.actionable}
				<button type="button" class="terminal-button" disabled={disabled || reading || !!failure} on:click={() => reviewDecision(item, true)}>Accept research</button>
			{/if}
			{#if item.declinable}
				<button type="button" class="terminal-button" disabled={disabled || reading || !!failure} on:click={() => reviewDecision(item, false)}>Decline research</button>
			{/if}
		{/if}
		{#if item.parent_mission_id}<a class="text-sc-accent underline" href={missionHref(item.parent_mission_id)}>Original paper investigation</a>{/if}
		{#if item.mission_id}<a class="text-sc-accent underline" href={missionHref(item.mission_id)}>Open research mission</a>{/if}
		{#if item.scope === 'paper_gap' && !item.mission_id}
			<a class="text-sc-accent underline" href={'/agents?tab=discoveries&paper=1&proposal=' + encodeURIComponent(item.source_id)}>Inspect paper evidence</a>
		{/if}
		{#if item.task_display_id}
			<a class="text-sc-accent underline" href={taskHref({ id: item.task_display_id, display_id: item.task_display_id }, missionHref(item.mission_id ?? undefined))}>Run {item.task_display_id}</a>
		{/if}
		{#if brain}<a class="text-sc-accent underline" href={brain}>Brain decision #{item.brain_id}</a>{/if}
		<button type="button" class="text-sc-accent underline" aria-expanded={expanded} disabled={reading || disabled} on:click={() => expanded = !expanded}>{reading ? 'Reading…' : expanded ? 'Hide history' : 'Decision history'}</button>
	</div>
	{#if failure}<p role="alert">{failure}</p>{/if}
	{#if expanded && detail}
		{#if (detail.scope === 'btc_overlap' || detail.scope === 'btc_range_gap') && detail.candidate && detail.state === 'completed' && !detail.receipt_hold && detail.outcome === 'supported_in_scope'}
			{@const idea = detail.candidate}
			<section class="grid min-w-0 gap-2 border-t border-sc-line pt-3" aria-label="Research candidate">
				<h5 class="font-semibold text-sc-ink">{idea.title}</h5>
				<p>{idea.mechanism}</p>
				<p>Control · {idea.control}</p>
				<p>Disproof rule · {idea.disproof}</p>
				<dl class="flex flex-wrap gap-x-6 gap-y-2 text-xs">
					<div><dt>Later window trades</dt><dd class="font-medium text-sc-ink">{count(idea.proposed_trades)} proposed · {count(idea.control_trades)} control</dd></div>
					<div><dt>Net change vs control</dt><dd class="font-medium text-sc-ink">{idea.gain_pp.toFixed(2)} pp</dd></div>
					<div><dt>With doubled costs</dt><dd class="font-medium text-sc-ink">{idea.stressed_gain_pp === null ? 'Unavailable' : idea.stressed_gain_pp.toFixed(2) + ' pp'}</dd></div>
				</dl>
				<p class="text-xs">Data through {timestamp(idea.cutoff)} · <a class="text-sc-accent underline" href={missionHref(idea.parent_mission_id)}>Original paper investigation</a></p>
				{#if idea.task_id}
					<a class="text-sc-accent underline" href={taskHref({ id: idea.task_id }, missionHref(item.mission_id ?? undefined))}>Developer task #{idea.task_id}</a>
				{:else if idea.can_submit && !idea.hold}
					<button class="terminal-button justify-self-start" type="button" {disabled} on:click={() => reviewCandidate(item, idea)}>Review developer task</button>
				{:else}
					<p class="text-xs text-sc-ink2">{idea.hold || 'Awaiting independent review.'}</p>
				{/if}
			</section>
		{/if}
		<div class="grid min-w-0 gap-1 border-t border-sc-line pt-2 text-xs">
			<p>Policy v{item.policy_version} · Evidence {item.evidence_digest}</p>
			<p>Worker ID · {plan.worker.identity} · Binding v{plan.worker.binding_version}</p>
			<p>Configuration · {plan.worker.configuration_digest}</p>
			{#each detail.history as step}
				<p>{timestamp(step.created_at)} · v{step.version} · {label(step.state)} · {step.reason}</p>
			{/each}
			{#if detail.setting_diff}
				{@const diff = detail.setting_diff}
				<div class="grid gap-1 border-l-2 border-sc-line2 pl-2">
					<p>Historical replay · {diff.setting} · {diff.baseline} → {diff.variant}. Current value · {diff.current ?? 'Unavailable'}.</p>
					{#if diff.stale || diff.current !== diff.baseline}
						<p class="text-[#e7b24a]">{diff.reason || 'The full replay configuration could not be confirmed.'} Do not apply this result.</p>
					{/if}
					<p>{diff.uncertainty}</p>
					<p>Rollback · {diff.rollback}</p>
				</div>
			{:else if item.scope === 'queue_replay'}
				<p class="text-[#e7b24a]">Current replay configuration unavailable. Do not apply this result.</p>
			{/if}
			{#if detail.usage}
				<p>Settled · {money(detail.usage.cost_microusd)} / {count(detail.usage.tokens)} tokens.
					Reserved · {money(detail.usage.pending_microusd)} / {count(detail.usage.pending_tokens)} tokens.</p>
			{:else if detail.mission_id}
				<p>Mission usage · Unavailable</p>
			{/if}
			{#if detail.assignment}
				<p>Single assignment · {detail.assignment.agent_id} · {label(detail.state)} · {detail.outcome ? label(detail.outcome) : 'Awaiting outcome'}.
					{#if detail.scope !== 'paper_gap'}Consumed experiments · {count(detail.usage?.experiments ?? null)}.{/if}
					One assignment cannot establish worker performance.</p>
				<details>
					<summary class="cursor-pointer">Worker alternatives at assignment</summary>
					{#each detail.assignment.alternatives as option}
						<p>{option.agent_id} · {option.eligible ? 'Eligible' : option.reason}</p>
					{/each}
				</details>
			{/if}
		</div>
	{/if}
</article>
