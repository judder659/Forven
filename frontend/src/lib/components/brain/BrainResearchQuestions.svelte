<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getResearchDecision, type DecisionDetail } from '$lib/api/researchPolicy';
	import { count, label, missionHref, money, timestamp } from '$lib/components/agents/missions/display';

	export let researchId: string;
	export let brainId: number;
	export let initialStatus: string | null | undefined;

	const questions = ['Why this research?', 'What happened?', 'What did it cost?', 'What can I do?'] as const;
	const scopes = { btc_overlap: 'Local BTC comparison', btc_range_gap: 'BTC range coverage study', synthetic: 'Synthetic demo', queue_replay: 'Simulated queue replay', paper_gap: 'Paper follow-up' };
	let selected: (typeof questions)[number] | null = null;
	let record: DecisionDetail | null = null;
	let failed = false;
	let revision = 0;
	$: status = record?.state ?? initialStatus;

	function clear() {
		revision++;
		record = null;
		selected = null;
		failed = false;
	}

	async function ask(question: (typeof questions)[number]) {
		clear();
		const request = revision;
		selected = question;
		try {
			const result = await getResearchDecision(researchId);
			if (request !== revision) return;
			const latest = result.history.at(-1);
			if (result.id !== researchId || result.brain_id !== brainId || !latest ||
				latest.version !== result.version || latest.state !== result.state ||
				!Object.hasOwn(scopes, result.scope) || !result.plan ||
				!/^[a-f0-9]{64}$/.test(result.evidence_digest) ||
				(result.mission_id !== null && !/^[a-f0-9]{32}$/.test(result.mission_id))) {
				failed = true;
				return;
			}
			record = result;
		} catch {
			if (request === revision) failed = true;
		}
	}

	onDestroy(clear);
</script>

<svelte:document on:visibilitychange={() => { if (document.hidden) clear(); }} />

<section class="grid gap-2 rounded-md border border-sc-line bg-sc-panel p-3 text-[13px] text-sc-ink">
	<p>Research status · {status ? label(status) : 'Unavailable'}</p>
	<h3 class="font-semibold">Ask about this research</h3>
	<p class="text-xs text-sc-ink2">Each question reads this decision only. No model call or action.</p>
	<div class="flex flex-wrap gap-2">
		{#each questions as question}
			<button type="button" class="terminal-button" aria-pressed={selected === question} on:click={() => ask(question)}>
				{question}
			</button>
		{/each}
	</div>
	<div aria-live="polite" class="grid gap-1">
		{#if failed}
			<p>Could not verify this research record. Check access and select a question to retry.</p>
		{:else if selected && !record}
			<p>Reading the decision…</p>
		{:else if record}
			<p class="font-medium">{scopes[record.scope]} · {label(record.mode)} · {label(record.state)}</p>
			{#if selected === questions[0]}
				<p>{record.plan.question}</p>
				<p>Control · {record.plan.control}</p>
				<p>{record.plan.reason}</p>
				<p>Alternative · {record.plan.alternative}</p>
			{:else if selected === questions[1]}
				<p>{record.reason}</p>
				{#if record.alternatives}<p>{record.alternatives.conclusion}</p>{/if}
				<p>Mission result · {record.outcome ? label(record.outcome) : 'Unknown'}</p>
				{#if record.setting_diff}
					<p>Simulated {record.setting_diff.setting} · {record.setting_diff.baseline} → {record.setting_diff.variant}. No setting changed.
						Current value · {record.setting_diff.current ?? 'Unavailable'}.</p>
					<p>{record.setting_diff.uncertainty}</p>
					{#if record.setting_diff.stale || record.setting_diff.current !== record.setting_diff.baseline}
						<p>{record.setting_diff.reason || 'The full replay configuration could not be confirmed.'} Do not apply this result.</p>
					{/if}
				{:else if record.scope === 'queue_replay'}
					<p>Current replay configuration unavailable. Do not apply this result.</p>
				{/if}
			{:else if selected === questions[2]}
				{#if record.usage && !record.receipt_hold}
					<p>Mission spend · {money(record.usage.cost_microusd)} and {count(record.usage.tokens)} tokens.</p>
					<p>Reserved · {money(record.usage.pending_microusd)} and {count(record.usage.pending_tokens)} tokens.</p>
				{:else}
					<p>Mission spend is unknown.</p>
				{/if}
				<p>Plan limit · {money(record.plan.max_microusd)} and {count(record.plan.max_tokens)} tokens.</p>
			{:else}
				<p>{record.reason}</p>
				<p>Stop condition · {record.plan.stop}</p>
				{#if record.mode === 'assisted' && record.state === 'pending' && (record.actionable || record.declinable) && !record.receipt_hold}
					<a class="text-sc-accent underline" href="/agents#decisions">{record.actionable ? 'Review and confirm' : 'Review and decline'} in Decisions</a>
				{:else if !record.mission_id}
					<p>No action available for this decision.</p>
				{/if}
			{/if}
			{#if record.receipt_hold}<p>Usage receipts need reconciliation.</p>{/if}
			<p class="mt-1 text-xs text-sc-ink3">Decision #{brainId} v{record.version} · {timestamp(record.changed_at)} · Policy v{record.policy_version}</p>
			<p class="text-xs text-sc-ink3">Evidence v{record.source_version} · {timestamp(record.source_at)} · {record.evidence_digest}</p>
			{#if record.mission_id}
				<a class="text-sc-accent underline" href={missionHref(record.mission_id)}>Open mission and review actions</a>
			{:else if record.scope === 'paper_gap'}
				<a class="text-sc-accent underline" href={'/agents?tab=discoveries&paper=1&proposal=' + encodeURIComponent(record.source_id)}>Inspect paper evidence</a>
			{/if}
		{/if}
	</div>
</section>
