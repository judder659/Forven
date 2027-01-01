<script lang="ts">
	import type { PaperSummary, TaskHealth } from '$lib/api/dashboard';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { plural } from '$lib/utils/agentsHub/format';

	export let health: TaskHealth | null;
	export let paper: PaperSummary | null;
	export let showPaper: boolean;

	function counts(running?: number, pending?: number) {
		return running == null || pending == null ? 'Counts unavailable' : running + ' running · ' + pending + ' queued';
	}
	$: queues = health?.queues;
</script>

<nav aria-label="Research activity" class:showPaper>
	<a href="/agents?tab=tasks">
		<i class="agents"><AgentIcon name="tasks" size={18} /></i>
		<span><strong>Agent tasks</strong>{counts(queues?.agent_running, queues?.agent_pending)}</span>
		<AgentIcon name="chevron" size={14} />
	</a>
	<a href="/brain">
		<i class="brain"><AgentIcon name="brief" size={18} /></i>
		<span><strong>Brain cycles</strong>{counts(queues?.brain_running, queues?.brain_pending)}</span>
		<AgentIcon name="chevron" size={14} />
	</a>
	{#if showPaper}
		<a href="/paper-trades">
			<i class="paper"><AgentIcon name="overview" size={16} /></i>
			<span><strong>Paper trading</strong>{paper ? plural(paper.totals.session_count, 'strategy', 'strategies') + ' · ' + paper.totals.open_count + ' open' : 'Counts unavailable'}</span>
			<AgentIcon name="chevron" size={14} />
		</a>
	{/if}
	<a href="/agents?tab=missions">
		<i class="missions"><AgentIcon name="missions" size={18} /></i>
		<span><strong>Missions</strong>Research &amp; findings</span>
		<AgentIcon name="chevron" size={14} />
	</a>
</nav>

<style>
	nav { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 1px; border: 1px solid #253146; border-radius: 13px; background: #253146; overflow: hidden; }
	.showPaper { grid-template-columns: repeat(4,minmax(0,1fr)); }
	a { display: flex; align-items: center; gap: 12px; padding: 12px 16px; background: #101824; color: #a4b5cc; font-size: 12.5px; }
	a:hover, a:focus-visible { background: #172438; color: #bcd9ff; outline-offset: -2px; }
	a > :global(svg) { margin-left: auto; color: #7288a4; }
	strong { display: block; font-weight: 550; color: #e4edfc; font-size: 14px; }
	i { display: grid; flex: none; place-items: center; width: 32px; height: 32px; background: color-mix(in srgb, currentColor 9%, transparent); border-radius: 9px; }
	.agents { color: #60dbbe; }
	.brain { color: #88bbff; }
	.paper { color: #6bcdf6; }
	.missions { color: #b8a0ff; }
	@container home (max-width: 930px) {
		a { gap: 8px; padding: 10px 12px; }
		a > :global(svg) { display: none; }
	}
	@container home (max-width: 800px) {
		.showPaper { grid-template-columns: repeat(2,minmax(0,1fr)); }
	}
	@container home (max-width: 620px) {
		nav { grid-template-columns: repeat(2,minmax(0,1fr)); }
		nav:not(.showPaper) a:last-child { grid-column: span 2; }
	}
	@container home (max-width: 430px) {
		i { display: none; }
		a { padding: 9px; font-size: 11.5px; }
		strong { font-size: 13px; }
	}
</style>
