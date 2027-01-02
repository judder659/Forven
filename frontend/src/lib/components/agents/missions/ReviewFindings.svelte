<script lang="ts">
	import type { MissionExperiment } from '$lib/api/researchMissions';
	import type { ReviewReplyAction, ReviewRecord } from '$lib/api/researchReviews';
	import { count, label, measure, money, timestamp } from './display';
	import { permitted, type ReviewEdit } from './reviewDecisions';
	import ReviewEvidence from './ReviewEvidence.svelte';

	export let experiment: MissionExperiment;
	export let record: ReviewRecord;
	export let enabled: boolean;
	export let disabled: boolean;
	export let choose: (edit: ReviewEdit) => void;

	$: review = record.review;
	$: missing = record.diagnostics.filter(check => check.required && check.status === 'unavailable');
	const outcomes: Record<ReviewReplyAction, string> = {
		respond: 'Responded', resolved: 'Resolved', refuted: 'Refuted', accepted_risk: 'Residual risk accepted', escalated: 'Escalated',
	};

	function quantity(value: number | null, unit?: string | null) {
		if (value == null) return 'Unavailable';
		if (unit?.toLowerCase() === 'microusd') return money(value);
		if (unit === 'percent') return measure(value, '%');
		if (unit === 'percentage_points' || unit === 'percentage points') return measure(value, ' pp');
		return measure(value, unit ? (unit === '%' ? unit : ' ' + unit.replace(/_/g, ' ')) : '');
	}
</script>

{#if record.holds.length || !record.eligible}
	<div class="grid min-w-0 gap-1 border-l-2 border-[#e7b24a] pl-3">
		<p class="font-medium text-sc-ink">Recommendation held</p>
		{#if record.holds.length}
			<ul class="list-inside list-disc text-xs">
				{#each record.holds as hold}<li>{label(hold)}</li>{/each}
			</ul>
		{:else}
			<p>{record.reason || 'Review requirements have not been met.'}</p>
		{/if}
		{#each missing as check}<p class="text-xs">Required evidence unavailable · {check.message}</p>{/each}
	</div>
{:else}
	<p>Review requirements met for observation only. The result carries no approval.</p>
{/if}

{#if record.state !== 'stale' && record.measured_context?.length}
	<div class="grid min-w-0 gap-1 text-xs">
		<h6 class="font-medium text-sc-ink">Calculated from the saved measurements</h6>
		{#each record.measured_context as item (item.code)}
			<p>{item.message}</p>
			<ReviewEvidence {experiment} ids={item.evidence_ids} />
		{/each}
	</div>
{/if}

<details class="grid min-w-0 text-xs">
	<summary class="cursor-pointer py-1 text-sc-accent">Evidence checks · {count(record.diagnostics.length)}</summary>
	<ul class="divide-y divide-sc-line">
		{#each record.diagnostics as check}
			<li class="grid min-w-0 gap-1 py-2">
				<p class="font-medium text-sc-ink">
					{label(check.code)} · {check.required ? 'Required' : 'Diagnostic'} ·
					<span class={check.status === 'pass' || check.status === 'not_applicable' ? '' : 'text-[#e7b24a]'}>
						{check.status === 'pass' && ['throughput', 'confirmation', 'comparator', 'cost_stress'].includes(check.code)
							? 'Measured' : label(check.status)}
					</span>
				</p>
				<p>{check.message}</p>
				{#if check.status !== 'not_applicable' && (check.value != null || check.threshold != null)}
					<p>{check.status === 'unavailable' ? 'Insufficient evidence' : 'Measured'} · {quantity(check.value ?? null, check.unit)}{#if check.threshold != null}{' · Threshold · '}{quantity(check.threshold, check.unit)}{/if}</p>
				{/if}
				<ReviewEvidence {experiment} ids={check.evidence_ids} />
			</li>
		{:else}
			<li>Evidence checks are unavailable.</li>
		{/each}
	</ul>
</details>

{#if review}
	<div class="grid min-w-0 gap-1">
		{#if review.summary}
			<h6 class="font-medium text-sc-ink">First critique{record.state === 'stale' ? ' · Historical only' : ''}</h6>
			<p>{review.summary}</p>
		{/if}
		<p class="text-xs text-sc-ink3">{review.reviewer === '@skeptic' ? 'Skeptic' : review.reviewer} · {label(review.independence)} · {review.route}</p>
		<p class="text-xs">Review usage · {count(review.usage.tokens)} tokens · {money(review.usage.cost_microusd)} settled</p>
		{#if review.usage.pending_tokens || review.usage.pending_microusd}
			<p class="text-xs text-[#e7b24a]">Pending · {count(review.usage.pending_tokens)} tokens · {money(review.usage.pending_microusd)}</p>
		{/if}
		<details class="min-w-0 text-xs">
			<summary class="cursor-pointer py-1 text-sc-accent">Review record and limits</summary>
			<p>Requested · {timestamp(review.created_at)}</p>
			{#if review.completed_at}<p>Completed · {timestamp(review.completed_at)}</p>{/if}
			<p>{record.terms.provider} · {record.terms.model} · {count(record.terms.max_tokens)} tokens · {money(record.terms.max_cost_microusd)} · {record.terms.timeout_seconds} seconds</p>
			<p>Review · {review.id}</p>
			<p>Evidence digest · {record.packet_digest}</p>
		</details>
	</div>

	{#each review.objections as item, index (item.id)}
		<article class="grid min-w-0 gap-2 rounded-md border border-sc-line2 bg-sc-bg p-3" aria-label={'Objection ' + (index + 1)}>
			<h6 class="font-medium text-sc-ink">{label(item.severity)} {label(item.kind).toLowerCase()} · {item.claim}</h6>
			<p>{item.rationale}</p>
			{#if item.severity === 'material' && item.kind !== 'concern'}
				<p class="text-xs text-[#e7b24a]">This issue stays open. A new revision is needed to correct the test or supply missing evidence.</p>
			{/if}
			<p><span class="text-sc-ink3">Suggested check</span> · {item.suggested_check}</p>
			<ReviewEvidence {experiment} ids={item.evidence_ids} />
			{#each item.responses as reply}
				<div class="grid min-w-0 gap-1 border-l-2 border-sc-line2 pl-3">
					<p class="text-xs text-sc-ink3">{outcomes[reply.action] ?? label(reply.action)} · {reply.actor === 'simulation-agent' ? 'Simulation Agent' : reply.actor} · {timestamp(reply.created_at)}</p>
					<p>{reply.reason}</p>
					<ReviewEvidence {experiment} ids={reply.evidence_ids} />
				</div>
			{:else}
				<p class="text-xs">No response recorded.</p>
			{/each}
			{#if permitted(record, { objectionId: item.id }, enabled)}
				<button type="button" disabled={disabled} class="terminal-button min-h-10 justify-self-start"
					on:click={() => choose({ objectionId: item.id })}>Respond to objection {index + 1}</button>
			{/if}
		</article>
	{:else}
		{#if record.state === 'reviewed'}<p>No objections were recorded.</p>{/if}
	{/each}
{/if}
