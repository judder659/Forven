<script lang="ts">
	import { onDestroy } from 'svelte';
	import { getMissionExperiment, type MissionExperiment, type MissionExperimentDetail } from '$lib/api/researchMissions';
	import { accessDenied, count, label, measure, money, sourceLabel, timestamp } from './display';

	export let experiment: MissionExperiment;
	export let onDenied: () => void;

	const sourceNames = {
		reddit: 'Reddit', youtube: 'YouTube', podcast: 'Podcast', blog: 'Blog',
		github: 'GitHub', forum: 'Forum', book: 'Book', paper: 'Paper',
	};

	let saved: MissionExperimentDetail | null = null;
	let pending = false;
	let open = false;
	let issue = '';
	let disposed = false;
	onDestroy(() => { disposed = true; });

	async function toggle() {
		if (pending) return;
		if (saved) {
			open = !open;
			return;
		}
		issue = '';
		pending = true;
		try {
			const response = await getMissionExperiment(experiment.id);
			if (disposed) return;
			const { scope, plan } = response;
			if (response.id !== experiment.id || response.mission_id !== experiment.mission_id ||
				response.revision !== experiment.revision || response.hypothesis_id !== experiment.hypothesis_id ||
				response.plan_digest !== experiment.plan_digest || !plan || plan.cutoff !== experiment.cutoff ||
				plan.rule_digest !== scope?.rule_digest || plan.source !== scope.source ||
				(experiment.schema_version === 2 && (plan.declaration?.schema_version !== 2 ||
					plan.declaration.subject !== experiment.subject || scope.subject !== experiment.subject)) ||
				(plan.subject === 'setting'
					? experiment.subject !== 'setting' || plan.source !== 'synthetic' ||
						plan.setting !== scope.study?.setting || plan.baseline !== scope.study.baseline || plan.variant !== scope.study.variant
					: experiment.subject === 'setting' || plan.market !== scope.market || plan.timeframe !== scope.timeframe)) {
				issue = 'The saved declaration does not match this revision. Refresh the mission to check its evidence.';
				return;
			}
			saved = response;
			open = true;
		} catch (error) {
			if (disposed) return;
			if (accessDenied(error)) return onDenied();
			issue = 'The frozen plan could not be read. The saved outcome is still available.';
		} finally {
			pending = false;
		}
	}
</script>

<button type="button" class="terminal-button my-2 min-h-10" disabled={pending} aria-expanded={open} on:click={toggle}>
	{pending ? 'Reading frozen plan…' : open ? 'Hide frozen plan' : issue ? 'Retry frozen plan' : 'Read frozen plan'}
</button>
{#if issue}<p role="alert" class="text-[#e7b24a]">{issue}</p>{/if}
{#if open && saved?.plan}
	{@const plan = saved.plan}
	<dl class="mb-3 grid min-w-0 gap-x-4 gap-y-2 border-b border-sc-line pb-3 text-sc-ink sm:grid-cols-[auto_minmax(0,1fr)]">
		<dt class="text-sc-ink3">Original question</dt><dd>{saved.scope.objective}</dd>
		{#if plan.declaration}
			<dt class="text-sc-ink3">Declared by</dt><dd>{plan.declaration.author}</dd>
			{#if !experiment.declaration}
				<dt class="text-sc-ink3">Primary outcome</dt><dd>{plan.declaration.primary_outcome}</dd>
				<dt class="text-sc-ink3">Alternative explanation</dt><dd>{plan.declaration.alternative}</dd>
				<dt class="text-sc-ink3">Minimum sample</dt><dd>{plan.declaration.sample}</dd>
			{/if}
			<dt class="text-sc-ink3">Trade-offs</dt><dd>{plan.declaration.tradeoffs}</dd>
			<dt class="text-sc-ink3">Disproof rule</dt><dd>{plan.declaration.disproof}</dd>
			<dt class="text-sc-ink3">Stopping rule</dt><dd>{plan.declaration.stop}</dd>
			<dt class="text-sc-ink3">Planned variants</dt><dd>{plan.declaration.variants.map(label).join(' · ')}</dd>
			<dt class="text-sc-ink3">Recorded comparisons</dt><dd>{count(experiment.evidence.filter(item => item.kind === 'preview').length)} of {count(plan.declaration.preview_limit)} planned receipts</dd>
		{/if}
		{#if plan.subject === 'setting'}
			<dt class="text-sc-ink3">Ideas in progress at once</dt><dd>{plan.baseline} (control) → {plan.variant} (trial)</dd>
			<dt class="text-sc-ink3">Worker policy</dt>
			<dd>{plan.worker_policy?.mode === 'headless' ? plan.simulation : 'Historical simulation with parallel execution assumed.'}</dd>
			<dt class="text-sc-ink3">Required improvement</dt><dd>At least {measure(plan.minimum_gain_pct, '%')} more distinct valid results per hour of active work on each queue</dd>
			{#if plan.quality}<dt class="text-sc-ink3">Valid result</dt><dd>{plan.quality}</dd>{/if}
			{#if plan.rollback}<dt class="text-sc-ink3">Restoration check</dt><dd>{plan.rollback}</dd>{/if}
			<dt class="text-sc-ink3">Maximum modeled cost</dt><dd>{money(plan.limits.max_cost_per_valid_microusd)} per valid result</dd>
			<dt class="text-sc-ink3">Workload limits</dt><dd>{measure(plan.limits.max_scan_p95_ms, ' ms')} scan delay at the 95th percentile · {count(plan.limits.max_failures)} failures · {count(plan.limits.max_duplicates)} duplicates</dd>
		{:else}
			<dt class="text-sc-ink3">Rule</dt><dd>{plan.rule}</dd>
			<dt class="text-sc-ink3">Entry timing</dt><dd>{plan.causal_timing}</dd>
			<dt class="text-sc-ink3">Input</dt><dd>{sourceLabel(plan.source)} · {plan.market} · {plan.timeframe} · {count(plan.bars)} bars after {count(plan.warmup)} warmup bars</dd>
			<dt class="text-sc-ink3">Selection starts</dt><dd>{timestamp(plan.start)}</dd>
			<dt class="text-sc-ink3">Later period starts</dt><dd>{timestamp(plan.later_start)}</dd>
			<dt class="text-sc-ink3">Normal costs</dt>
			<dd>{plan.fee_bps} bps fee · {plan.slippage_bps} bps slippage · {plan.include_funding ? 'Funding included' : 'Funding excluded'} ({plan.funding_source})</dd>
			{#if plan.declaration?.subject === 'strategy' && plan.registered_sources?.length}
				<dt class="text-sc-ink3">Idea sources</dt>
				<dd class="min-w-0 [overflow-wrap:anywhere]">
					<p>Context only. These references explain where the idea came from. They contribute no measurements to the result.</p>
					<ul class="divide-y divide-sc-line">
						{#each plan.registered_sources as source}
							<li class="grid min-w-0 gap-1 py-2">
								{#if source?.use === 'context_only' && Object.hasOwn(sourceNames, source.source_type) &&
									/^HAT-[0-9a-f]{12}$/.test(source.reference) && /^[0-9a-f]{64}$/.test(source.revision) &&
									typeof source.has_caveats === 'boolean'}
									<p>{sourceNames[source.source_type]} · <span class="font-plex-mono">{source.reference}</span></p>
									<p>Recorded {timestamp(source.recorded_at)} · {source.has_caveats ? 'Caveats recorded' : 'No caveats recorded'}</p>
									<p class="text-sc-ink3">Revision · <span class="font-plex-mono">{source.revision}</span></p>
								{:else}
									<p>Source details unavailable.</p>
								{/if}
							</li>
						{/each}
					</ul>
				</dd>
			{/if}
			{#if !plan.declaration}
				<dt class="text-sc-ink3">Primary comparison</dt><dd>{plan.primary}</dd>
				<dt class="text-sc-ink3">Disproof rule</dt><dd>{plan.disproof}</dd>
				<dt class="text-sc-ink3">Stopping rule</dt><dd>{plan.stop}</dd>
			{/if}
		{/if}
		<dt class="text-sc-ink3">Prior observations</dt><dd>{count(plan.prior_evidence_ids?.length)}</dd>
	</dl>
{/if}
