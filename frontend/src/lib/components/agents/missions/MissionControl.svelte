<script lang="ts">
	import type { ActivityRun, AgentFleet, AgentYield } from '$lib/api/agentsHub';
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import AgentIcon from '../AgentIcon.svelte';
	import MainnetResearch from '../MainnetResearch.svelte';
	import BrainAssignments from './BrainAssignments.svelte';
	import BrainMissionsPanel from './BrainMissionsPanel.svelte';
	import InvestigationBoard from './InvestigationBoard.svelte';
	import ResearchFindings from './ResearchFindings.svelte';
	import ResearchWork from './ResearchWork.svelte';

	export let now: number;
	export let fleet: AgentFleet | null;
	export let activity: ActivityRun[];
	export let produced: AgentYield | null;
	export let activityError: string | null;
	export let yieldError: string | null;
	export let fleetError: string | null;
	export let loading: boolean;
	export let canCreate: boolean;
	export let hasHistory: boolean;

	let controls: MainnetResearch;
	let assignments: BrainAssignments;
	let brainMissions: BrainMissionsPanel;
	let expanded = false;
	let research: MainnetResearchStatus | null = null;
	let pending = true;
	let issue = '';

	$: names = Object.fromEntries((fleet?.agents ?? []).map(agent => [agent.id, agent.name]));
	$: mode = fleetError ? null : fleet?.autonomy?.mode;
	$: modeLabel = mode === 'auto' ? 'Full Auto' : mode === 'semi_auto' ? 'Semi-auto' : mode === 'manual' ? 'Manual' : '';
	$: enabled = research?.active && !research.hold;
	$: status = research?.hold ? 'On hold' : !enabled ? 'Checks off'
		: research?.pending ? 'Check pending' : research?.investigating ? 'Investigating' : 'Monitoring';

	export async function refresh() {
		await Promise.all([controls?.refresh(), assignments?.refresh(), brainMissions?.refresh()]);
	}

	function jump(id: string) {
		const target = document.getElementById(id);
		target?.focus({ preventScroll: true });
		target?.scrollIntoView({ block: 'start' });
	}
</script>

<div class="control" data-testid="mission-control">
	<header>
		<div class="heading">
			<h2>Mission control</h2>
			{#if modeLabel}<span class="mode" title="Brain automation mode">{modeLabel}</span>{/if}
			{#if research}
				<span class="state" class:active={enabled}><i></i>Mainnet · {status}</span>
				{#if research.last_check}
					<time title={shortDateTime(research.last_check)}>Checked {ago(research.last_check, now)}</time>
				{/if}
			{:else if pending}<span>Reading investigations…</span>{/if}
		</div>
		<div class="links">
			{#if research || issue}
				<button type="button" aria-expanded={expanded} aria-controls="mission-settings" on:click={() => expanded = !expanded}>
					<AgentIcon name="setup" size={15} /> Research controls
				</button>
			{/if}
			{#if hasHistory || canCreate}
				<button type="button" on:click={() => jump('paper-workspace')}>Paper missions ↓</button>
			{/if}
		</div>
	</header>

	{#if issue && !expanded}
		<p role="status">{issue} <button type="button" class="retry" on:click={() => void controls.refresh()}>Retry</button></p>
	{:else if research?.hold && !expanded}
		<p role="status">{research.hold}</p>
	{/if}

	<!-- Keep a single status reader and the original operator confirmations. -->
	<div id="mission-settings" hidden={!expanded}>
		<MainnetResearch bind:this={controls} controlsOnly on:status={event => {
			pending = false;
			research = event.detail;
			if (!research && !issue) expanded = false;
		}} on:issue={event => issue = event.detail} />
	</div>

	{#if research}
		<InvestigationBoard {research} {now} />
		<BrainMissionsPanel bind:this={brainMissions} {names} {now} />
		<ResearchFindings {research} />
	{:else}
		<BrainMissionsPanel bind:this={brainMissions} {names} {now} />
	{/if}
	<ResearchWork {fleet} {activity} {produced} {now} {loading} {activityError} {yieldError} {fleetError} />
	<BrainAssignments bind:this={assignments} {names} {now} />
</div>

<style>
	.control { display: grid; min-width: 0; grid-template-columns: minmax(0, 1fr); gap: 16px; color: #a4b5cc; font-size: 13px; line-height: 1.5; }
	header, .heading, .links, .state, button { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
	header { justify-content: space-between; }
	h2 { margin: 0; font-size: 19px; font-weight: 600; letter-spacing: -.025em; color: #edf4ff; }
	.mode { border: 1px solid #2d425e; border-radius: 6px; background: #132137; padding: 2px 7px; font-size: 12px; color: #9dc9ff; }
	.state { gap: 7px; }
	.state i { height: 6px; width: 6px; background: currentColor; border-radius: 50%; }
	.state.active { color: #60dfc3; }
	.state.active i { box-shadow: 0 0 9px #60dfc355; }
	.links button { background: #111c2c; color: #c3d6ef; border: 1px solid #2b3c54; padding: 7px 11px; border-radius: 9px; gap: 7px; }
	.links button:hover, .links button[aria-expanded=true] { background: #1c304b; color: #e9f1fe; }
	.retry { display: inline; color: #8dbfff; }
	#mission-settings :global(#mainnet-research) { background: #101824; padding: 16px; border-radius: 14px; }
	@media (max-width: 580px) {
		.heading { gap: 7px 10px; }
		.state { flex-basis: 100%; }
		.links button { font-size: 12px; padding: 7px; }
	}
</style>
