<script lang="ts">
	import type { ActivityRun, AgentFleet, AgentYield, YieldStrategy } from '$lib/api/agentsHub';
	import { typeLabel } from '$lib/utils/agentsHub/agents';
	import { plural } from '$lib/utils/agentsHub/format';
	import { classifyArchive } from '$lib/utils/forge/causes';
	import { stageLabel } from '$lib/utils/forge/status';
	import { ago, elapsed, parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { taskHref } from '$lib/utils/navigationLinks';
	import AgentAvatar from '../AgentAvatar.svelte';
	import AgentIcon from '../AgentIcon.svelte';
	import { missionHref } from './display';

	export let fleet: {
		agents: Pick<AgentFleet['agents'][number], 'id' | 'name' | 'running'>[];
		run_counts?: AgentFleet['run_counts'];
	} | null;
	export let activity: ActivityRun[];
	export let produced: AgentYield | null;
	export let now: number;
	export let loading = false;
	export let activityError: string | null = null;
	export let fleetError: string | null = null;
	export let yieldError: string | null = null;

	let selectedAgent = '';
	let stage = '';
	let limit = 5;

	type Finished = ActivityRun & { outcome: Exclude<ActivityRun['outcome'], 'open'> };
	const outcomes = { ok: 'Completed', failed: 'Failed', blocked: 'Blocked', stopped: 'Stopped' };
	$: names = new Map(fleet?.agents.map(agent => [agent.id, agent.name]));
	$: agentName = (id: string) => names.get(id) || (id === '@skeptic' ? 'Skeptic' : id || 'Unknown agent');

	// The fleet and recent runs refresh independently. A resumed task can
	// temporarily appear on both. Brain cycles have their own B… IDs.
	$: recent = activity.filter((run): run is Finished => run.outcome !== 'open');
	$: finished = new Map(recent.map(run => [run.display_id, parseUtc(run.completed_at)]));
	$: running = (fleet?.agents ?? []).flatMap(agent => agent.running
		.filter(run => (finished.get(run.display_id) ?? -1) < (parseUtc(run.started_at) ?? 0))
		.map(run => ({ ...run, agent_id: agent.id, outcome: 'open' as const })));
	$: activeIds = new Set(running.map(run => run.display_id));
	$: reviews = fleet?.run_counts?.['@skeptic']?.running ?? 0;
	$: runs = [...running, ...recent.filter(run => !activeIds.has(run.display_id))];
	$: ids = [...new Set(runs.map(run => run.agent_id))];
	$: if (selectedAgent && !ids.includes(selectedAgent)) selectedAgent = '';
	$: visible = selectedAgent ? runs.filter(run => run.agent_id === selectedAgent) : runs;

	// Yield is ordered newest first, with the stage at the time of the read.
	$: strategies = produced?.strategies ?? [];
	$: stages = [...new Set(strategies.map(item => item.stage).filter(Boolean))];
	$: if (stage && !stages.includes(stage)) stage = '';
	$: matches = stage ? strategies.filter(item => item.stage === stage) : strategies;

	function verdict(item: YieldStrategy) {
		if (item.stage !== 'archived' && item.stage !== 'rejected') return '';
		const cause = classifyArchive(item.notes, item.status_reason);
		return cause.key === 'other' ? cause.clause : [cause.label, cause.detail].filter(Boolean).join(' · ');
	}
</script>

<div class="team" data-testid="research-work">
	<div class="panels">
		<section aria-label="Team activity">
			<header>
				<h2>Team activity</h2>
				<a href="/agents?tab=tasks">All runs <AgentIcon name="chevron" size={13} /></a>
			</header>
			<div class="filter">
				<p>Current and recent runs</p>
				{#if ids.length > 1}
					<select aria-label="Filter activity by agent" bind:value={selectedAgent}>
						<option value="">All agents</option>
						{#each ids as id (id)}<option value={id}>{agentName(id)}</option>{/each}
					</select>
				{/if}
			</div>
			{#if fleetError || activityError}
				<p role="status">Some runs may be missing or out of date.</p>
			{/if}
			{#if reviews && (!selectedAgent || selectedAgent === '@skeptic') && !running.some(run => run.agent_id === '@skeptic')}
				<a class="review" href="/agents?tab=tasks&agent=%40skeptic">
					<AgentAvatar id="@skeptic" size={28} /> Skeptic · {plural(reviews, 'review')} running <AgentIcon name="chevron" size={13} />
				</a>
			{/if}
			<ol>
				{#each visible as run (run.display_id)}
					{@const brain = run.type === 'brain_invoke'}
					{@const detail = run.outcome === 'open' ? run.detail : run.error || run.summary}
					{@const at = run.outcome === 'open' ? run.started_at : run.completed_at}
					<li>
						<a class="entry" href={brain ? '/brain?tab=decisions' : taskHref(run, missionHref())}
							title={brain ? 'Open Brain decision history' : 'Open run ' + run.display_id}>
							<AgentAvatar id={run.agent_id} size={32} />
							<div class="text">
								<div class="line">
									<strong>{agentName(run.agent_id)}</strong>
									<span class:working={run.outcome === 'open'} class:issue={run.outcome === 'blocked' || run.outcome === 'failed'}>
										{run.outcome === 'open' ? 'Running' : outcomes[run.outcome]}
									</span>
									<time title={shortDateTime(at)}>{run.outcome === 'open' ? elapsed(at, now) : ago(at, now)}</time>
								</div>
								<p>{run.title || typeLabel(run.type)}</p>
								{#if detail}<p class="detail">{detail}</p>{/if}
							</div>
						</a>
					</li>
				{:else}
					{#if !fleetError && !activityError && !reviews}
						<li class="empty">{loading ? 'Loading team activity…' : 'No current or recent runs.'}</li>
					{/if}
				{/each}
			</ol>
		</section>

		<section aria-label="Team strategy output">
			<header>
				<h2>Strategy output</h2>
				<a href="/lab">The Forge <AgentIcon name="chevron" size={13} /></a>
			</header>
			{#if yieldError}
				<p role="status">{produced ? 'Showing earlier strategy results.' : 'Strategy results are unavailable.'}</p>
			{/if}
			{#if produced}
				<div class="filter">
					<p>{strategies.length.toLocaleString()} created by agents · last {produced.days === 1 ? '24 hours' : plural(produced.days, 'day')}</p>
					{#if stages.length > 1}
						<select aria-label="Filter strategies by current stage" bind:value={stage} on:change={() => limit = 5}>
							<option value="">All stages</option>
							{#each stages as key (key)}<option value={key}>{stageLabel(key)}</option>{/each}
						</select>
					{/if}
				</div>
				<ol>
					{#each matches.slice(0, limit) as item (item.id)}
						{@const reason = verdict(item)}
						<li>
							<a class="entry" href={'/lab/strategy/' + encodeURIComponent(item.id)}>
								<div class="text">
									<div class="line">
										<strong class="id">{item.id}</strong>
										<span class="stage" class:retired={['archived', 'rejected', 'backtest_failed'].includes(item.stage)}>{stageLabel(item.stage)}</span>
										<time title={shortDateTime(item.created_at)}>{ago(item.created_at, now)}</time>
									</div>
									<p>{agentName(item.agent_id)}{reason ? ' · ' + reason : ''}</p>
								</div>
								<AgentIcon name="chevron" size={14} />
							</a>
						</li>
					{:else}
						<li class="empty">New agent-created strategies will appear here.</li>
					{/each}
					{#if limit < matches.length}
						<li><button type="button" on:click={() => limit += 10}>Show more strategies ({matches.length - limit} remaining)</button></li>
					{/if}
				</ol>
			{:else if !yieldError}
				<p class="empty">{loading ? 'Loading strategy output…' : 'No strategy report available.'}</p>
			{/if}
		</section>
	</div>
</div>

<style>
	.team { container: team / inline-size; min-width: 0; color: #a4b5cc; font-size: 12.5px; line-height: 1.5; }
	.panels { display: grid; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); gap: 14px; }
	section { min-width: 0; border: 1px solid #253146; border-radius: 14px; background: linear-gradient(125deg, #111a28, #0e1521); padding: 16px; }
	header, .filter, .line { display: flex; flex-wrap: wrap; align-items: center; gap: 5px 9px; }
	header, .filter { justify-content: space-between; }
	h2 { color: #e9f1fe; font-size: 16px; font-weight: 600; letter-spacing: -.3px; }
	a, button { color: #8dbfff; display: flex; align-items: center; gap: 4px; font-weight: 500; }
	a:hover, button:hover { color: #e9f1fe; }
	.filter { margin: 8px 0; min-height: 30px; }
	select { min-width: 0; max-width: 100%; color: #c7d5e7; border: 1px solid #2b3b53; border-radius: 7px; padding: 4px 7px; background: #0c1420; }
	ol { max-height: 338px; overflow-y: auto; scrollbar-width: thin; scrollbar-color: #304158 transparent; }
	li, .review { border-top: 1px solid #233044; }
	.entry, .review { padding: 11px 4px; gap: 11px; overflow-wrap: anywhere; }
	.entry { color: #c7d5e7; font-weight: 400; }
	.entry:hover, .review:hover { background: #18263a; }
	.entry:focus-visible { outline-offset: -2px; }
	.text { min-width: 0; flex: 1; }
	strong { color: #e9f1fe; font-size: 13.5px; font-weight: 550; }
	.id { color: #a9cdff; font-variant-numeric: tabular-nums; }
	time { margin-left: auto; color: #93a8c3; font-size: 11.5px; }
	.line span { font-size: 12px; color: #a7bbd2; }
	.line .working { color: #60dfbe; }
	.line .issue { color: #ffb876; }
	.line .stage { color: #a7cbff; background: #1b304a; border-radius: 5px; padding: 1px 6px; }
	.line .retired { color: #b0bfd4; background: #1c293b; }
	.text p { margin-top: 3px; }
	.detail { color: #a4b5cc; font-size: 12px; }
	button, .empty, [role=status] { padding: 12px 0; }
	@container team (width < 740px) {
		.panels { grid-template-columns: minmax(0,1fr); }
		section { padding: 13px; }
	}
</style>
