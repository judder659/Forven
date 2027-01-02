<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { ActivityRun, AgentFleet } from '$lib/api/agentsHub';
	import { fmtCost, fmtSeconds, fmtSpend, fmtTokens } from '$lib/utils/agentsHub/format';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import AgentAvatar from './AgentAvatar.svelte';

	export let fleet: AgentFleet;
	export let activity: ActivityRun[];
	export let now: number;
	export let loading = false;
	export let error: string | null = null;

	const dispatch = createEventDispatcher<{ all: void }>();
	const outcomes: Record<ActivityRun['outcome'], string> = {
		ok: 'completed', failed: 'failed', blocked: 'blocked', stopped: 'stopped', open: 'in progress'
	};
	$: names = new Map(fleet.agents.map(({ id, name }) => [id, name]));

	function metadata(run: ActivityRun): string {
		return [
			run.seconds === null ? '' : fmtSeconds(run.seconds),
			run.tokens > 0 ? fmtTokens(run.tokens) + ' tokens' : '',
			run.spend_details ? fmtSpend(run.spend_details) : run.cost_usd ? fmtCost(run.cost_usd) : ''
		].filter(Boolean).join(' · ');
	}
</script>

<article class="activity" data-testid="agents-activity">
	<header>
		<h2>Activity</h2>
		<button type="button" on:click={() => dispatch('all')}>
			All runs
			<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
				<path d="M4 12h16m-6-6 6 6-6 6" />
			</svg>
		</button>
	</header>

	{#if error}
		<p role="status">{activity.length ? 'Showing earlier activity. ' : ''}{error}</p>
	{/if}
	{#if activity.length}
		<ol>
			{#each activity as run (run.display_id)}
				{@const name = names.get(run.agent_id) ?? (run.agent_id === '@skeptic' ? 'Skeptic' : run.agent_id)}
				{@const at = run.completed_at ?? run.started_at}
				{@const detail = metadata(run)}
				{@const reason = run.error || run.summary}
				<li data-testid="agents-activity-row">
					{#snippet entry()}
						<AgentAvatar id={run.agent_id} size={30} />
						<span class="copy">
							<strong>{name}</strong>
							<span class:issue={run.outcome === 'failed' || run.outcome === 'blocked'}>{outcomes[run.outcome]}</span>
							· {run.title}
						</span>
						<time datetime={at ?? undefined} title={shortDateTime(at)}>{ago(at, now).replace('just now', 'Now').replace(' ago', '')}</time>
					{/snippet}
					{#if run.type === 'brain_invoke'}
						<!-- Brain cycles use their own queue, so B… isn't an agent task URL. -->
						<details>
							<summary>{@render entry()}</summary>
							<div class="more">
								<p>{reason || run.title}</p>
								<p>{run.display_id}{detail ? ' · ' + detail : ''}</p>
							</div>
						</details>
					{:else}
						<a
							href={`/tasks/${encodeURIComponent(run.display_id)}?returnTo=%2Fagents`}
							title={[run.title, reason, detail].filter(Boolean).join('\n')}
						>
							{@render entry()}
						</a>
					{/if}
				</li>
			{/each}
		</ol>
	{:else if !error}
		<p aria-busy={loading}>{loading ? 'Loading activity…' : 'No finished runs yet.'}</p>
	{/if}
</article>

<style>
	.activity {
		display: flex;
		flex-direction: column;
		min-width: 0;
		height: 100%;
		padding: 16px;
		color: #e9f1fe;
		background: linear-gradient(125deg, #111a28, #0e1521);
		border: 1px solid #253146;
		border-radius: 14px;
	}
	header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
	h2 { font-size: 16px; font-weight: 600; letter-spacing: -0.32px; line-height: 1.3; }
	button { display: flex; align-items: center; gap: 5px; color: #8dbfff; font-size: 12px; font-weight: 500; }
	button:hover { color: white; text-decoration: underline; text-underline-offset: 3px; }
	p { color: #a9bdd6; font-size: 12px; overflow-wrap: anywhere; }
	ol {
		flex: 1 1 0;
		height: 0;
		min-height: 310px;
		margin-inline: -8px;
		padding-inline: 4px;
		overflow-y: auto;
		scrollbar-width: thin;
		scrollbar-color: #304158 transparent;
	}
	li { --pad: 12px; position: relative; }
	li:not(:last-child)::after {
		position: absolute;
		content: '';
		left: 19px;
		top: calc(var(--pad) + 34px);
		bottom: calc(4px - var(--pad));
		border-left: 1px solid #304158;
		pointer-events: none;
	}
	a, summary {
		display: flex;
		align-items: flex-start;
		gap: 10px;
		padding: var(--pad) 4px;
		border-radius: 8px;
		cursor: pointer;
		color: #c7d4e6;
		font-size: 13px;
		line-height: 1.55;
	}
	summary::-webkit-details-marker { display: none; }
	a:hover, summary:hover, details[open] { background: #1a273b; border-radius: 8px; }
	.more { padding: 0 10px 10px 44px; }
	.more p + p { margin-top: 6px; }
	.copy {
		display: -webkit-box;
		flex: 1;
		overflow: hidden;
		overflow-wrap: anywhere;
		-webkit-box-orient: vertical;
		-webkit-line-clamp: 2;
		line-clamp: 2;
	}
	details[open] .copy { display: block; -webkit-line-clamp: unset; line-clamp: none; }
	strong { font-weight: 600; color: #e9f2ff; }
	.issue { color: #ffb876; }
	time { color: #92a4bc; font-size: 11px; white-space: nowrap; padding-top: 1px; }
	@container dashboard (width >= 1220px) {
		li { --pad: 14px; }
	}
	@container dashboard (681px <= width < 1050px) {
		header { margin-bottom: 5px; }
		li { --pad: 10px; }
		ol { min-height: 238px; }
		a, summary { font-size: 12px; line-height: 1.5; }
		.copy { -webkit-line-clamp: 3; line-clamp: 3; }
	}
	@container dashboard (width < 681px) {
		.activity { padding: 13px; }
		a, summary { font-size: 12.5px; }
	}
</style>
