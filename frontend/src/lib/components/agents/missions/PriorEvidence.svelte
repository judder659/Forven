<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getPriorEvidence, type PriorEvidencePage } from '$lib/api/researchFindings';
	import { accessDenied, count, discoveriesHref, label, timestamp } from './display';

	export let missionId: string;
	export let experimentId: string;
	export let onDenied: () => void;

	let loading = false;
	let message = '';
	let prior: PriorEvidencePage | null = null;
	let ticket = 0;

	function close() {
		ticket++;
		loading = false;
		message = '';
		prior = null;
	}

	onDestroy(close);

	async function show() {
		close();
		const current = ticket;
		loading = true;
		try {
			const result = await getPriorEvidence(missionId, experimentId);
			if (current !== ticket) return;
			if (result.mission_id !== missionId || result.experiment_id !== experimentId) throw new Error('Stale evidence');
			prior = result;
		} catch (error) {
			if (current !== ticket) return;
			if (accessDenied(error)) onDenied();
			message = 'Prior evidence is unavailable. Check access, the source and the Discoveries switch.';
		} finally {
			if (current === ticket) loading = false;
		}
	}
</script>

<svelte:window on:blur={close} />
<svelte:document on:visibilitychange={() => { if (document.hidden) close(); }} />

<section aria-label="Prior evidence" class="grid min-w-0 gap-2 [overflow-wrap:anywhere]">
	<button type="button" class="terminal-button min-h-10 justify-self-start" aria-expanded={!!prior}
		disabled={loading} on:click={() => prior ? close() : void show()}>
		{prior ? 'Hide prior evidence' : 'Show prior evidence'}
	</button>
	{#if loading}<p role="status">Checking saved studies…</p>{/if}
	{#if message}<p role="alert">{message}</p>{/if}
	{#if prior}
		<p>Other missions saved by {timestamp(prior.as_of)}, when this plan was frozen. Only matching studies with measurements cited in the plan and still available today appear here.</p>
		{#if prior.study_count}
			<p class="font-medium text-sc-ink">
				{count(prior.study_count)} earlier {prior.study_count === 1 ? 'study' : 'studies'} ·
				{count(prior.input_count)} distinct input {prior.input_count === 1 ? 'set' : 'sets'}
			</p>
			<p>Examples group repeated runs on the same inputs. Repeats cannot independently confirm the result.</p>
			<ul class="grid min-w-0 divide-y divide-sc-line">
				{#each prior.related as example (example.finding.id)}
					{@const item = example.finding}
					<li class="grid min-w-0 gap-1 py-3">
						<p class="font-medium text-sc-ink">{label(item.conclusion)} · Version {item.version}</p>
						<p>{item.summary}</p>
						<p>{example.reason}</p>
						<a class="justify-self-start text-sc-accent underline" href={discoveriesHref(item.mission_id, item.id)}>View prior study in Discoveries</a>
					</li>
				{/each}
			</ul>
		{:else}
			<p role="status">No comparable saved study qualifies. This does not establish that the idea is new.</p>
		{/if}
	{/if}
</section>
