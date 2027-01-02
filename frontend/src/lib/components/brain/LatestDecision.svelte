<script lang="ts">
	import type { BrainDecisionDetail, BrainLastCycleSummary } from '$lib/api/brain';
	import { networkOrb } from '../agents/networkOrb';
	import { label, runStatusLabel } from '../agents/missions/display';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { plural } from '$lib/utils/agentsHub/format';
	import { decisionEvidence } from './decisionEvidence';
	import AgentAvatar from '../agents/AgentAvatar.svelte';
	import AgentIcon from '../agents/AgentIcon.svelte';

	export let cycle: BrainLastCycleSummary | null;
	export let detail: BrainDecisionDetail | null;
	export let total: number;
	export let incomplete: boolean;
	export let now: number;

	$: evidence = decisionEvidence(detail?.action_taken);
	$: linked = detail?.linked_tasks ?? [];
	$: status = detail?.outcome_display || cycle?.outcome_display || 'pending';
	$: summary = evidence.response || cycle?.situation_summary?.trim();
	$: href = '/brain?tab=decisions' + (cycle ? '&d_id=' + cycle.id : '');
</script>

<section aria-label="Latest decision">
	<header>
		<h2>Latest decision</h2>
		<a href="/brain?tab=decisions">{total > 0 ? 'All ' + plural(total, 'decision') : 'Decision history'} →</a>
	</header>
	<div class="spotlight">
		<div class="orb" aria-hidden="true"><canvas use:networkOrb></canvas></div>
		<div class="info">
			{#if cycle}
				<div class="meta">
					<a href={href}>#{cycle.id}</a>
					<span class="outcome" data-state={status}>{label(status)}</span>
					<time title={shortDateTime(cycle.created_at)}>{ago(cycle.created_at, now)}</time>
				</div>
				{#if summary}
					<p class="response">{#if !evidence.response}<strong>Context · </strong>{/if}{summary}</p>
				{:else}
					<p>No summary recorded for this decision.</p>
				{/if}
				<div class="meta lower">
					{#if evidence.actions.length}
						<span>{plural(evidence.actions.length, evidence.toolCalls ? 'tool call' : 'action')}</span>
					{/if}
					<span>{plural(detail ? linked.length : cycle.linked_task_count, 'linked task')}</span>
					<a href={href}>Inspect decision →</a>
				</div>
				{#if incomplete}<p class="mt-2">Showing the overview only. Decision details couldn’t be loaded.</p>{/if}
			{:else}
				<p class="response">{total ? 'Latest decision unavailable' : 'No decisions recorded yet'}</p>
				<p>{total ? 'Open decision history to see saved records.' : 'The next saved cycle will appear here with its response and any tasks it assigned.'}</p>
			{/if}
		</div>
	</div>
	{#each linked.slice(0, 3) as task (task.id)}
		<a class="linked" href={taskHref(task, '/brain')}>
			<AgentAvatar id={task.agent_id || ''} size={26} />
			<span>{task.title || task.display_id || taskDisplayId(task.id)}</span>
			{label(runStatusLabel(task.status || 'unknown'))}
			<AgentIcon name="chevron" size={14} />
		</a>
	{/each}
	{#if linked.length > 3}<a class="block mt-2" href={href}>View all {linked.length} linked tasks →</a>{/if}
</section>

<style>
	section {
		display: flex; flex-direction: column; padding: 18px 20px; min-width: 0; border: 1px solid #293952;
		border-radius: 14px; background: radial-gradient(ellipse at 8% 55%, #132a46, transparent 55%), linear-gradient(115deg,#0b1423,#101824);
	}
	header, .meta, .linked { display: flex; align-items: center; gap: 8px 12px; flex-wrap: wrap; }
	header { justify-content: space-between; }
	h2 { font-size: 16px; color: #e9f1fe; font-weight: 600; }
	a { color: #8dbfff; }
	a:hover { color: #c7e2ff; }
	.spotlight { display: grid; grid-template-columns: minmax(125px,23%) minmax(0,1fr); align-items: center; gap: 14px; flex-grow: 1; padding: 16px 0 6px; }
	.orb { width: 100%; max-width: 186px; aspect-ratio: 1; position: relative; }
	canvas { position: absolute; width: 138%; height: 138%; inset: -19%; pointer-events: none; }
	.meta { font-size: 12.5px; }
	.outcome { background: #22334d; color: #b4d2ff; padding: 2px 8px; border-radius: 6px; }
	.outcome[data-state=success] { background: #123733; color: #61e2bf; }
	.outcome:is([data-state=failed],[data-state=failure],[data-state=timed_out]) { background: #36222e; color: #ffa8b1; }
	.response { margin: 11px 0; font-size: 16px; line-height: 1.55; color: #edf4ff; white-space: pre-line; display: -webkit-box; -webkit-line-clamp: 5; line-clamp: 5; -webkit-box-orient: vertical; overflow: hidden; }
	.response strong { color: #a4b5cc; font-weight: 500; }
	.lower a { margin-left: auto; font-size: 13px; }
	.linked { border-top: 1px solid #253146; padding: 10px 0; color: #a4b5cc; }
	.linked:last-child { padding-bottom: 0; }
	.linked span { flex: 1; color: #e9f1fe; }
	.linked:hover span { color: #8dbfff; }
	@container brain (max-width: 580px) {
		section { padding: 14px; }
		.spotlight { display: block; position: relative; padding: 12px 0 6px; }
		.orb { position: absolute; top: 5px; left: 0; width: 48px; }
		.meta:first-child { min-height: 36px; padding-left: 57px; gap: 5px 8px; }
		.info > .response:first-child { padding-left: 57px; min-height: 36px; }
		.response { font-size: 15px; }
		.lower a { margin-left: 0; }
		.linked { gap: 7px; }
	}
</style>
