<script lang="ts">
	import type { BrainOverview } from '$lib/api/brain';
	import AgentAvatar from '../agents/AgentAvatar.svelte';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { runStatusLabel, label } from '../agents/missions/display';
	import { agentLabel } from '../tasks/taskSummary';
	import { typeLabel } from '$lib/utils/agentsHub/agents';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';

	export let overview: BrainOverview;
	export let now: number;
	let backlog = false;
	let filter = '';
	let expanded = false;

	function status(raw: string | null) {
		const state = (raw || 'unknown').toLowerCase();
		if (state === 'pending') return 'queued';
		if (state === 'error') return 'failed';
		return runStatusLabel(state);
	}

	function color(name: string) {
		switch (name) {
			case 'running': return '#77bcff';
			case 'reviewed': case 'done': case 'completed': return '#59dabc';
			case 'blocked': case 'paused': return '#efbc77';
			case 'failed': return '#ff99a6';
			case 'queued': case 'pending': return '#b6a2ff';
			default: return '#a4b5cc';
		}
	}

	function select(next: string) {
		filter = next;
		expanded = false;
	}

	$: tasks = backlog ? overview.active_tasks : overview.recent_tasks;
	$: groups = Array.from(new Set(tasks.map(task => status(task.status)))).map(key => ({
		key, count: tasks.filter(task => status(task.status) === key).length,
	}));
	$: rows = filter ? tasks.filter(task => status(task.status) === filter) : tasks;
</script>

<section aria-label="Brain tasks">
	<header>
		<h2>Brain tasks</h2>
		<a href="/agents?tab=tasks">All runs →</a>
	</header>
	<div class="mode" role="group" aria-label="Task list">
		<button type="button" aria-pressed={!backlog} on:click={() => { backlog = false; select(''); }}>Recent</button>
		<button type="button" aria-pressed={backlog} on:click={() => { backlog = true; select(''); }}>Unfinished &amp; failed</button>
	</div>
	{#if tasks.length}
		<div class="bar" aria-hidden="true">
			{#each groups as group}
				<i style:flex-grow={group.count} style:background={color(group.key)} class:dim={filter && filter !== group.key}></i>
			{/each}
		</div>
		<div class="legend" role="group" aria-label="Filter tasks by status">
			<button type="button" aria-pressed={!filter} on:click={() => select('')}>All {tasks.length}</button>
			{#each groups as group (group.key)}
				<button type="button" aria-pressed={group.key === filter} on:click={() => select(filter === group.key ? '' : group.key)}>
					<i style:background={color(group.key)}></i>{label(group.key)} {group.count}
				</button>
			{/each}
		</div>
		{#if backlog}
			<p>{overview.stats.active_tasks > tasks.length ? `Showing ${tasks.length} of ${overview.stats.active_tasks} tasks. ` : ''}Includes failures from the last 24 hours.</p>
		{/if}
	{/if}
	{#each rows.slice(0, expanded ? rows.length : 5) as task (task.id)}
		{@const state = status(task.status)}
		{@const finished = state === 'failed' && task.completed_at}
		{@const date = finished || task.created_at}
		<div class="task">
			<AgentAvatar id={task.agent_id || ''} size={34} />
			<div class="body">
				<a class="title" href={taskHref(task, '/brain')}>{task.title || label(typeLabel(task.type))}</a>
				<div class="byline">
					<span>{agentLabel(task.agent_id)}</span> · {task.display_id || taskDisplayId(task.id)}
					{#if task.strategy_id}
						· <a href={'/lab/strategy/' + encodeURIComponent(task.strategy_id)}>{task.strategy_id}</a>
					{/if}
				</div>
				{#if task.error}
					<details><summary>View error</summary><p>{task.error}</p></details>
				{/if}
			</div>
			<div class="meta">
				<span style:color={color(state)}>{label(state)}</span>
				<time title={(finished ? 'Failed ' : 'Created ') + shortDateTime(date)}>{ago(date, now)}</time>
			</div>
			<AgentIcon name="chevron" size={14} />
		</div>
	{:else}
		<p>{filter ? 'No tasks with this status in the current list.' : backlog ? 'No unfinished tasks or recent failures.' : 'No runs assigned to or by Brain yet.'}
			{#if filter}<button type="button" on:click={() => select('')}>Clear filter</button>{/if}
		</p>
	{/each}
	{#if rows.length > 5}
		<button class="more" type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>
			{expanded ? 'Show fewer tasks' : 'Show ' + (rows.length - 5) + ' more'}
		</button>
	{/if}
</section>

<style>
	section { background: #101824; border: 1px solid #253146; border-radius: 14px; min-width: 0; padding: 18px 20px 10px; }
	header, .mode, .legend, button { display: flex; gap: 6px; align-items: center; }
	header { justify-content: space-between; }
	h2 { color: #e9f1fe; font-size: 16px; font-weight: 600; }
	a, button { color: #8dbfff; }
	a:hover, button:hover { color: #c7e2ff; }
	.mode { margin: 12px 0; border-radius: 8px; background: #0a121e; border: 1px solid #253146; padding: 3px; width: fit-content; }
	.mode button, .legend button { padding: 5px 9px; color: #a4b5cc; font-weight: 500; border-radius: 6px; }
	button[aria-pressed=true] { color: #edf4ff; background: #20314a; }
	button:hover { color: #edf4ff; }
	.bar { display: flex; gap: 3px; height: 6px; border-radius: 4px; overflow: hidden; margin-top: 16px; }
	.dim { opacity: .25; }
	.legend { flex-wrap: wrap; margin: 8px -4px; font-size: 12px; gap: 3px; }
	.legend i { width: 7px; height: 7px; border-radius: 50%; }
	.legend button { padding: 4px 7px; }
	.task { position: relative; border-top: 1px solid #243044; display: grid; grid-template-columns: auto minmax(0,1fr) auto auto; gap: 12px; padding: 12px 0; align-items: center; }
	.title { color: #e9f1fe; font-size: 14px; font-weight: 500; }
	.title::after { content: ''; position: absolute; inset: 0; }
	.byline, .meta, details { font-size: 12px; }
	.byline { margin-top: 3px; }
	.byline a, details, time { position: relative; }
	.meta { text-align: right; }
	time { display: block; margin-top: 3px; }
	details { margin-top: 4px; color: #ffb4ba; cursor: pointer; }
	p { margin: 10px 0 14px; white-space: pre-wrap; }
	.more { margin: 5px auto; padding: 4px 10px; }
	@container brain (max-width: 520px) {
		section { padding: 14px 13px 8px; }
		.task { grid-template-columns: auto minmax(0,1fr); gap: 4px 10px; align-items: start; }
		.task > :global(svg) { display: none; }
		.meta { grid-column: 2; display: flex; gap: 8px; }
		time { margin: 0; }
		.mode button { font-size: 12px; }
	}
</style>
