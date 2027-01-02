<script lang="ts">
	import { onMount } from 'svelte';
	import type { MissionExperiment } from '$lib/api/researchMissions';
	import type { ResolutionAction, ReviewRecord } from '$lib/api/researchReviews';
	import { count, money, requestKey } from './display';
	import { actionNames, evidenceLabel, objectionFor, reviewButtons, type Decision, type ReviewEdit } from './reviewDecisions';

	export let experiment: MissionExperiment;
	export let record: ReviewRecord;
	export let edit: ReviewEdit;
	export let locked: boolean;
	export let onSubmit: (decision: Decision) => void;
	export let onCancel: () => void;

	const objection = objectionFor(record, edit);
	const choices = objection?.allowed_actions.filter(action => Object.hasOwn(actionNames, action)) ?? [];
	const refs = new Set(objection?.evidence_ids);
	const evidence = [...new Set(record.evidence_ids)].filter(id =>
		experiment.evidence.some(item => item.id === id && !item.missing_reason)
	).sort((a, b) => Number(refs.has(b)) - Number(refs.has(a)));
	const title = typeof edit === 'string' ? reviewButtons[edit] : 'Respond to objection';
	const hasReference = evidence.some(id => refs.has(id));
	const allReferences = refs.size > 0 && [...refs].every(id => evidence.includes(id));
	let selected: string[] = [];
	let action: ResolutionAction | '' = choices.length === 1 ? choices[0] : '';
	let reason = '';
	let heading: HTMLHeadingElement;
	onMount(() => heading.focus());

	$: citations = action === 'ask_author' ? [...refs] : selected;
	$: valid = reason.trim().length > 0 && reason.trim().length <= 500 &&
		(!objection || (action && choices.includes(action) && citations.length <= 32 &&
			(action === 'ask_author' ? allReferences : selected.some(id => refs.has(id)))));
	function prepare() {
		if (locked || !valid) return;
		const intent = { expected_version: record.version, command_id: requestKey(), reason: reason.trim() };
		if (typeof edit === 'string') {
			const { max_tokens, max_cost_microusd } = record.terms;
			onSubmit({
				path: 'review', id: experiment.id, before: record,
				body: { ...intent, action: edit, packet_digest: record.packet_digest, max_tokens, max_cost_microusd },
			});
		} else if (record.review && objection && action) {
			onSubmit({
				path: 'response', id: record.review.id, before: record,
				body: { ...intent, action, objection_id: objection.id, evidence_ids: [...citations] },
			});
		}
	}
</script>

<form class="grid min-w-0 gap-3 rounded-md border border-sc-line2 bg-sc-panel p-3" aria-label={title} on:submit|preventDefault={prepare}>
	<h6 class="scroll-mt-20 font-medium text-sc-ink" tabindex="-1" bind:this={heading}>{title} · Review version {record.version}</h6>
	{#if objection}
		<p>{objection.claim}</p>
		<label class="grid min-w-0 gap-1">
			<span>Response type</span>
			<select required class="terminal-select min-w-0 max-w-full" bind:value={action} disabled={locked}>
				<option value="" disabled>Choose a response</option>
				{#each choices as choice}<option value={choice}>{actionNames[choice]}</option>{/each}
			</select>
		</label>
		{#if action === 'respond'}
			<p class="text-xs">This is a single reply. The objection stays open for a separate decision.</p>
		{:else if action === 'ask_author'}
			<p class="text-xs">The original Simulation Agent provides a fixed summary of the cited evidence. This uses the single reply and leaves the objection open for a separate decision. No model call, spending or new experiment follows.</p>
			<p class="text-xs">Your reason stays in the audit. Only the Simulation Agent’s reply appears in the response history.</p>
		{:else if action === 'resolved' || action === 'refuted'}
			<p class="text-xs">Explain how the records show a correction or disprove the objection. This decision is final.</p>
		{:else if action === 'accepted_risk' || action === 'escalated'}
			<p class="text-xs">The concern stays visible. Unresolved material objections still block a recommendation. This decision is final.</p>
		{/if}
		<fieldset class="grid min-w-0 gap-1" disabled={locked}>
			<legend class="text-sc-ink">{action === 'ask_author' ? 'Evidence for readback' : 'Cite evidence'}</legend>
			{#if action === 'ask_author' && allReferences}
				{#each citations as id}
					<p>{evidenceLabel(experiment, id)} · <span class="font-plex-mono text-xs text-sc-ink3">{id}</span></p>
				{/each}
			{:else if action !== 'ask_author' && hasReference}
				<p class="text-xs">Select at least one source cited by this objection. You can cite up to 32 records.</p>
				{#each evidence as id}
					<label class="flex min-w-0 cursor-pointer items-start gap-2 py-1">
						<input type="checkbox" class="mt-1 accent-sc-accent" value={id} bind:group={selected}
							disabled={selected.length >= 32 && !selected.includes(id)} />
						<span class="min-w-0">
							{evidenceLabel(experiment, id)}{#if refs.has(id)} · Cited by reviewer{/if}
							<span class="block font-plex-mono text-xs text-sc-ink3">{id}</span>
						</span>
					</label>
				{/each}
			{:else}
				<p role="alert" class="text-[#e7b24a]">The cited evidence is unavailable. A response requires a matching reference.</p>
			{/if}
		</fieldset>
		<p class="text-xs">The response stays with the original critique. It cannot authorize further work or clear a failed required check.</p>
	{:else if edit === 'request'}
		<p>Ask a simulated reviewer to examine the frozen evidence before seeing any reply. The review has its own limits.</p>
		<p class="text-xs">{record.terms.provider} · {record.terms.model} · Up to {count(record.terms.max_tokens)} tokens · {money(record.terms.max_cost_microusd)} · {record.terms.timeout_seconds} seconds</p>
	{:else if edit === 'reconcile'}
		<p>Settle the saved receipt. If this review is still authorized, settlement may also finalize its saved critique. There is no new request or charge.</p>
	{:else}
		<p>Request a stop for this review. The experiment and its evidence stay available.</p>
	{/if}
	<label class="grid min-w-0 gap-1">
		<span>{action === 'ask_author' ? 'Reason for author request' : objection ? 'Reason for response' : 'Reason for review decision'}</span>
		<textarea class="terminal-input min-w-0" rows="3" required maxlength="500" bind:value={reason} disabled={locked}></textarea>
	</label>
	<div class="flex flex-wrap gap-2">
		<button type="submit" class="terminal-button-primary min-h-10" disabled={locked || !valid}>Check decision</button>
		<button type="button" class="terminal-button min-h-10" on:click={onCancel}>Discard changes</button>
	</div>
</form>
