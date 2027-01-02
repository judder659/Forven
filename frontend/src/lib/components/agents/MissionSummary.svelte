<script lang="ts">
	import { createEventDispatcher, onMount } from 'svelte';
	import type { MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import { getResearchMission, type MissionReport, type ResearchMission } from '$lib/api/researchMissions';
	import { missionRow, type MissionRow } from './activeMissions';
	import { accessDenied, count, measure, readError, signed, timestamp } from './missions/display';
	import AgentIcon from './AgentIcon.svelte';

	export let row: MissionRow;
	export let mainnet: MainnetResearchStatus | null;

	const dispatch = createEventDispatcher<{ close: void; open: void; denied: unknown }>();
	let dialog: HTMLDialogElement;
	let mission: ResearchMission | null = null;
	let problem = '';
	$: experiment = mission?.experiments.at(-1);
	$: result = experiment?.report;
	$: study = mainnet?.investigating ? mainnet.report?.study : null;
	$: discovery = mainnet?.automation;
	$: current = mission ? missionRow(mission) : row;
	$: missing = row.kind !== 'mission' && (!mainnet?.active || (row.kind === 'discovery' && !discovery?.enabled));

	function sample(leg: MissionReport['proposed']): string {
		if (leg.marked_open == null) return count(leg.trades) + ' trade records';
		return count(leg.trades) + (leg.trades === 1 ? ' close' : ' closes') + ' · ' + count(leg.marked_open) + ' marked open';
	}

	onMount(() => {
		let mounted = true;
		const origin = document.activeElement;
		if (dialog.showModal) dialog.showModal();
		else dialog.setAttribute('open', '');
		if (row.kind === 'mission') {
			getResearchMission(row.id).then(record => {
				if (!mounted) return;
				if (record.id === row.id) mission = record;
				else problem = 'Mission details unavailable.';
			}).catch(error => {
				if (!mounted) return;
				if (accessDenied(error)) dispatch('denied', error);
				else problem = readError(error);
			});
		}
		return () => {
			mounted = false;
			dialog?.close?.();
			if (origin instanceof HTMLElement && origin.isConnected) origin.focus();
		};
	});
</script>

<dialog bind:this={dialog} aria-labelledby="mission-summary-title"
	on:cancel|preventDefault={() => dispatch('close')}
	on:click={event => { if (event.target === dialog) dispatch('close'); }}
	class="m-auto max-h-[90dvh] w-[min(94vw,470px)] overflow-y-auto rounded-[18px] border border-[#314058] bg-[#101927] p-0 text-[13px] leading-relaxed text-[#b6c6db] shadow-2xl backdrop:bg-[#030812ad] backdrop:backdrop-blur-sm">
	<div class="grid min-w-0 gap-3.5 p-5 [overflow-wrap:anywhere]">
		<header class="flex min-w-0 items-start justify-between gap-3">
			<h2 id="mission-summary-title" class="m-0 text-lg font-semibold leading-tight tracking-tight text-[#e9f1fe]">{current.title}</h2>
			<button class="grid h-7 w-7 shrink-0 place-items-center rounded-lg border border-[#314058] hover:bg-[#1a2a40]" aria-label="Close summary" on:click={() => dispatch('close')}>
				<AgentIcon name="close" />
			</button>
		</header>
		{#if missing || problem}
			<p>{problem || 'This research is no longer active.'}</p>
		{:else}
			<div class="flex items-center justify-between gap-2 text-xs">
				<span>{current.subtitle}</span>
				<span class="rounded-md bg-[#8096b416] px-2 py-1">{mainnet?.hold && row.kind !== 'mission' ? 'On hold' : current.stage}</span>
			</div>
			{#if row.kind === 'mission'}
				{#if mission}
					{#if experiment}
						<div>
							<p><b>Control</b> {experiment.control}</p>
							<p><b>Test</b> {experiment.claim}</p>
						</div>
					{/if}
					{#if result?.subject === 'setting'}
						<div>
							<p class="mb-2 text-xs">Simulation · Primary replay · Valid results per hour</p>
							<div class="grid grid-cols-2 gap-2.5">
								{#each [result.primary.baseline, result.primary.variant] as replay, i}
									<div class="block">
										{i ? 'Test' : 'Control'} · {count(replay.effective_limit)} at once
										<strong>{measure(replay.valid_per_hour)}</strong>
										{count(replay.valid)} valid results
									</div>
								{/each}
							</div>
						</div>
					{:else if result}
						<div>
							<p class="mb-2 text-xs">Later period · Net return at normal costs</p>
							<div class="grid grid-cols-2 gap-2.5">
								{#each [result.control, result.proposed] as leg, i}
									<div class="block">
										{i ? 'Test' : 'Control'}
										<strong>{signed(leg.net_pct, '%')}</strong>
										{sample(leg)}
									</div>
								{/each}
							</div>
						</div>
					{/if}
					{#if result?.summary || mission.summary}
						<div class="block"><b>What we know</b><p>{result?.summary || mission.summary}</p></div>
					{/if}
					<p><b>Next step</b> {mission.next_action}</p>
				{:else}
					<p role="status">Loading comparison…</p>
				{/if}
			{:else if mainnet}
				{#if mainnet.hold}<p>{mainnet.hold}</p>{/if}
				{#if row.kind === 'discovery' && discovery}
					<p>{discovery.detail}</p>
					<p><b>Reviewer</b> {discovery.model}</p>
					{#if discovery.next_check}<p><b>Next check</b> {timestamp(discovery.next_check)}</p>{/if}
				{:else if study}
					<div>
						<p><b>Control</b> {study.control}</p>
						<p><b>Test</b> {study.test}</p>
					</div>
					<div class="block"><b>Evidence</b><p>{study.evidence}</p></div>
					<p>{study.conclusion}</p>
					{#if study.state === 'waiting'}<p><b>Follow-up</b> {timestamp(study.due_at)}</p>{/if}
				{:else}
					{#each mainnet.report?.findings ?? [] as finding}
						<div class="block"><b>{finding.title}</b><p>{finding.evidence}</p></div>
					{/each}
					{#if mainnet.next_check}<p><b>Next check</b> {timestamp(mainnet.next_check)}</p>{/if}
				{/if}
			{/if}
		{/if}
		{#if !missing}
			<button class="rounded-lg border border-[#314058] px-3 py-2 text-center font-medium text-[#8dbfff] hover:bg-[#1a2a40]" on:click={() => dispatch('open')}>
				{row.kind === 'mission' ? 'Open mission' : 'View mainnet research'} →
			</button>
		{/if}
	</div>
</dialog>

<style>
	p { margin: 0; }
	p + p { margin-top: 6px; }
	b { color: #e9f1fe; font-weight: 600; }
	.block { padding: 13px; border-radius: 11px; border: 1px solid #253146; background: #0b1320; }
	strong { font-size: 21px; color: #e9f1fe; display: block; margin-block: 4px; font-weight: 600; }
	.block:nth-child(2) strong { color: #8dbfff; }
</style>
