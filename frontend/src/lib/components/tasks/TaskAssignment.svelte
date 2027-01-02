<script lang="ts">
	import type { TaskContainer } from '$lib/api/lifecycle';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { taskAssignment } from './taskAssignment';

	export let task: TaskContainer;
	$: brief = taskAssignment(task);
	$: coverage = brief.coverage;
</script>

<section class="assignment" data-testid="task-assignment" aria-label="Assignment">
	<h2><AgentIcon name="missions" size={17} />{brief.heading}</h2>
	{#if brief.objective}
		<p class="objective">{brief.objective}</p>
	{:else if !brief.facts.length}
		<p class="context">No assignment brief recorded.</p>
	{/if}
	{#if brief.context}<p class="context">{brief.context}</p>{/if}
	{#if brief.facts.length}
		<dl class="facts">
			{#each brief.facts as fact (fact.label)}
				<div>
					<dt>{fact.label}</dt>
					<dd>{fact.value}</dd>
				</div>
			{/each}
		</dl>
	{/if}
	{#if coverage}
		<div class="coverage">
			<h3>Portfolio at assignment
				{#if coverage.live !== null}<span> · {coverage.live} live {coverage.live === 1 ? 'strategy' : 'strategies'}</span>{/if}
			</h3>
			{#if coverage.direction || coverage.long !== null}
				<div class="mix">
					{#if coverage.direction}<span>{coverage.direction}</span>{/if}
					{#if coverage.long !== null}
						<div class="split">
							<div class="track" aria-hidden="true"><div style:width={coverage.long + '%'}></div></div>
							<span>Closed trades · {coverage.long}% long · {100 - coverage.long}% short</span>
						</div>
					{/if}
				</div>
			{/if}
			{#each [{ label: 'Underrepresented', values: coverage.missing }, { label: 'Overrepresented', values: coverage.crowded }] as group}
				{#if group.values.length}
					<div class="coins">
						<span>{group.label}</span>
						<div class="flex flex-wrap gap-1.5">
							{#each group.values as coin}
								<span class="coin" class:target={coin === brief.target}>{coin}</span>
							{/each}
						</div>
					</div>
				{/if}
			{/each}
		</div>
	{/if}
	{#if brief.description}
		{#key task.id}
			<details>
				<summary>Original instructions</summary>
				<div class="original">{brief.description}</div>
			</details>
		{/key}
	{/if}
</section>

<style>
	.assignment {
		container: assignment / inline-size;
		min-width: 0;
		padding: clamp(14px, 2vw, 20px);
		border: 1px solid #253146;
		border-radius: 14px;
		background: #101824;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.55;
		overflow-wrap: anywhere;
		font-variant-numeric: tabular-nums;
	}
	h2 { margin: 0; display: flex; gap: 8px; align-items: center; font-size: 14px; font-weight: 550; color: #a7ccff; }
	.objective { margin: 10px 0 0; font-size: 18px; font-weight: 550; line-height: 1.4; color: #edf4ff; letter-spacing: -.02em; }
	.context { margin: 6px 0 0; color: #b5c6dc; font-size: 14px; }
	.facts { margin-top: 16px; display: flex; flex-wrap: wrap; gap: 1px; border: 1px solid #253146; background: #253146; border-radius: 10px; overflow: hidden; }
	.facts div { flex: 1 1 125px; min-width: 0; padding: 10px 13px; background: #0c1420; }
	dt { font-size: 12px; }
	dd { margin-top: 2px; font-size: 15px; color: #e9f1fe; font-weight: 550; }
	.coverage, details { margin-top: 16px; padding-top: 14px; border-top: 1px solid #253146; }
	.coverage { display: grid; gap: 10px; }
	h3 { color: #e1eaf8; margin: 0; font-weight: 550; font-size: 14px; }
	h3 span { color: #a4b5cc; font-size: 12.5px; font-weight: 400; }
	.mix, .coins, .split { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; }
	.mix { color: #c4d5ed; justify-content: space-between; }
	.split { color: #a4b5cc; font-size: 12px; gap: 8px; }
	.track { width: 72px; background: #ae98e9; border-radius: 3px; height: 5px; overflow: hidden; }
	.track div { height: 100%; background: #61c7db; }
	.coins > span { width: 115px; }
	.coins > div { flex: 1 1 180px; min-width: 0; }
	.coin { font-size: 12px; padding: 1px 7px; border-radius: 5px; background: #1c293b; color: #c5d6ec; }
	.coin.target { background: #203b56; color: #aed4ff; box-shadow: inset 0 0 0 1px #37577b; }
	summary { color: #8dbfff; cursor: pointer; }
	summary:hover { text-decoration: underline; text-underline-offset: 3px; }
	.original { margin-top: 12px; white-space: pre-wrap; line-height: 1.75; color: #bdcde1; }
	@container assignment (max-width: 440px) {
		.objective { font-size: 16px; }
		.facts div { flex-basis: 100%; display: flex; justify-content: space-between; gap: 12px; align-items: baseline; }
		dd { margin: 0; font-size: 14px; }
	}
</style>
