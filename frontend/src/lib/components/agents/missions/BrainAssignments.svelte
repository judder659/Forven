<script lang="ts">
	import { onMount } from 'svelte';
	import { getBrainDecision, getBrainDecisions, type BrainDecisionDetail } from '$lib/api/brain';
	import { taskHref, taskDisplayId } from '$lib/utils/navigationLinks';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import { createPoller } from '$lib/utils/polling';
	import AgentAvatar from '../AgentAvatar.svelte';
	import { label, runStatusLabel } from './display';

	export let names: Record<string, string>;
	export let now: number;
	let decision: BrainDecisionDetail | null = null;
	let error = false;
	let loaded = false;
	let revision = 0;

	// Only the decision detail links work to a cycle. Timestamps and matching
	// strategy names aren't evidence that Brain assigned a particular task.
	export async function refresh() {
		const request = ++revision;
		try {
			const { items } = await getBrainDecisions({ hasTasks: true, limit: 1 });
			if (request !== revision) return;
			const latest = items[0];
			const detail = latest ? await getBrainDecision(latest.id) : null;
			if (request !== revision) return;
			if (detail && (detail.id !== latest.id || !Array.isArray(detail.linked_tasks))) throw new Error();
			decision = detail;
			error = false;
		} catch {
			if (request !== revision) return;
			decision = null;
			error = true;
		} finally {
			if (request === revision) loaded = true;
		}
	}

	onMount(() => {
		const poller = createPoller(refresh, 60_000, false);
		void refresh();
		poller.start();
		return () => { revision++; poller.stop(); };
	});
</script>

<section class="assignments" aria-label="Brain assignments" data-testid="brain-assignments">
	<header>
		<AgentAvatar id="brain" size={36} />
		<div class="min-w-0 grow">
			<h3>Latest delegation</h3>
			{#if decision}
				<a href={'/brain?tab=decisions&d_id=' + decision.id}>
					Brain decision #{decision.id} · <time title={shortDateTime(decision.created_at)}>{ago(decision.created_at, now)}</time>
				</a>
			{:else}
				<p>{!loaded ? 'Reading decisions…' : error ? 'Decision history unavailable.' : 'No decisions with linked tasks yet.'}</p>
			{/if}
		</div>
		<a href="/brain?tab=decisions">Decision history →</a>
	</header>
	{#if decision}
		{#if decision.situation_summary?.trim()}
			<details>
				<summary>What prompted this decision?</summary>
				<p class="whitespace-pre-wrap">{decision.situation_summary}</p>
			</details>
		{/if}
		<ul>
			{#each decision.linked_tasks.slice(0, 4) as task (task.id)}
				<li>
					<a class="task" href={taskHref(task, '/agents?tab=missions')}>
						<AgentAvatar id={task.agent_id || ''} size={30} />
						<span class="min-w-0">
							<strong>{task.title || (task.type && label(task.type)) || task.display_id || taskDisplayId(task.id)}</strong>
							<span>{task.agent_id ? names[task.agent_id] || label(task.agent_id.replace(/-/g, ' ')) : 'Unassigned'} · {task.display_id || taskDisplayId(task.id)}</span>
						</span>
						<span>{task.status ? label(runStatusLabel(task.status)) : 'Unknown'}</span>
					</a>
				</li>
			{/each}
		</ul>
		{#if decision.linked_tasks.length > 4}
			<a class="block pt-2" href={'/brain?tab=decisions&d_id=' + decision.id}>All {decision.linked_tasks.length} linked tasks →</a>
		{/if}
	{/if}
</section>

<style>
	.assignments { padding: 16px 18px; min-width: 0; border-radius: 14px; border: 1px solid #253146; background: #101824; color: #a4b5cc; font-size: 13px; }
	header { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
	h3 { color: #e9f1fe; font-size: 16px; font-weight: 600; }
	a, summary { color: #8dbfff; cursor: pointer; }
	a:hover, summary:hover { color: #c6e1ff; }
	details { margin-top: 10px; }
	details p { margin-top: 6px; max-width: 90ch; }
	li { border-top: 1px solid #253146; }
	ul:not(:empty) { margin-top: 12px; }
	.task { display: grid; grid-template-columns: auto minmax(0,1fr) auto; gap: 10px; align-items: center; padding: 10px 0; color: #a4b5cc; font-size: 12px; }
	.task strong { display: block; font-weight: 500; font-size: 14px; color: #e9f1fe; }
	.task:hover strong { color: #8dbfff; }
	@media (max-width: 560px) {
		.assignments { padding: 13px; }
		.task { grid-template-columns: auto minmax(0,1fr); gap: 3px 10px; }
		.task > span:last-child { grid-column: 2; }
	}
</style>
