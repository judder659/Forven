<script lang="ts">
	import type { MissionReport, ResearchMission } from '$lib/api/researchMissions';
	import { taskDisplayId, taskHref } from '$lib/utils/navigationLinks';
	import { count, label, measure, missionHref, money, providerSummary, signed, timestamp } from './display';
	import FrozenPlan from './FrozenPlan.svelte';
	import SettingsResult from './SettingsResult.svelte';
	import ExperimentReview from './ExperimentReview.svelte';

	export let mission: ResearchMission;
	export let fixtureTokens: number;
	export let canReconcile: boolean;
	export let onReconcile: (id: string) => void;
	export let onDenied: () => void;
	export let reviewEnabled: boolean;
	export let reviewLocked: boolean;
	export let reviewOwner: string | null;
	export let refreshToken: number;
	export let reviewVersions: Record<string, number> | undefined = undefined;
	export let onReviewActivity: (id: string, active: boolean) => void;

	$: ({ limits, usage } = mission);
	$: revisions = new Map(mission.experiments.map(item => [item.id, item.revision]));
	$: unavailable = new Map(mission.attempts.filter(item => item.missing_reason).map(item => [item.task_id, item.missing_reason]));
	$: balances = [
		{ name: 'Experiments', used: usage.experiments, pending: 0, cap: limits.max_experiments, format: count },
		{ name: 'Tokens', used: usage.tokens, pending: usage.pending_tokens, cap: limits.max_tokens, format: count },
		{ name: 'Model cost', used: usage.cost_microusd, pending: usage.pending_microusd, cap: limits.max_cost_microusd, format: money },
	];
	const reviewStates = new Set(['held', 'dispatched', 'conflict', 'overrun']);
	function sample(leg: MissionReport['proposed']): string {
		if (leg.marked_open == null) return `${count(leg.trades)} trade records`;
		return `${count(leg.trades)} ${leg.trades === 1 ? 'close' : 'closes'} · ${count(leg.marked_open)} marked open`;
	}
	const diagnostics = [
		['Earlier period · Normal costs', 'normal', 'early'],
		['Earlier period · Double costs', 'double_cost', 'early'],
		['Later period · Double costs', 'double_cost', 'later'],
	] as const;
</script>

{#each [...mission.experiments].reverse() as experiment (experiment.id)}
	{@const result = experiment.report}
	{@const setting = experiment.subject === 'setting' || mission.subject === 'setting'}
	{@const declaration = experiment.declaration}
	<section id={'experiment-' + experiment.id} class="terminal-card grid min-w-0 gap-3 p-4" aria-label={'Experiment revision ' + experiment.revision}>
		<header class="flex flex-wrap items-center justify-between gap-2">
			<h4 class="text-[14px] font-semibold text-sc-ink">
				{experiment.conclusion ? label(experiment.conclusion) : 'Planned comparison'}
			</h4>
			<a class="text-xs text-sc-ink3 hover:underline" href={'#experiment-' + experiment.id}>Revision {experiment.revision} · {label(experiment.state)}</a>
		</header>
		{#if experiment.prior_observations}
			<p class="rounded-md border border-sc-line bg-sc-raise p-3 text-xs">
				{count(experiment.prior_observations)} earlier {experiment.prior_observations === 1 ? 'measurement was' : 'measurements were'} visible when this plan was frozen.
				{#if setting}
					These simulated queues have been used before. Repeating them adds no independent confirmation.
				{:else}
					Check the earlier evidence before treating this comparison as independent.
				{/if}
			</p>
		{/if}
		{#if !result && experiment.runs?.length}
			<div>
				<h5 class="mb-1 text-xs font-medium text-sc-ink">Declared comparisons</h5>
				<ol class="divide-y divide-sc-line text-xs" aria-label="Declared comparisons">
					{#each experiment.runs as run}
						<li class="flex flex-wrap justify-between gap-1 py-1">
							<span>{label(run.scenario)} · {label(run.leg)}</span>
							<span class={run.status === 'unconfirmed' ? 'text-[#e7b24a]' : 'text-sc-ink'}>
								{run.status === 'unconfirmed' ? 'Started · result unconfirmed' : label(run.status)}
							</span>
						</li>
					{/each}
				</ol>
			</div>
		{/if}
		{#if result?.subject === 'setting'}
			{#if result.summary !== mission.summary}<p>{result.summary}</p>{/if}
			<SettingsResult {result} />
		{:else if result}
			<div class="grid min-w-0 gap-px overflow-hidden rounded-md border border-sc-line bg-sc-line sm:grid-cols-3">
				{#each [{ name: 'Filtered', leg: result.proposed }, { name: 'Control', leg: result.control }] as row}
					<div class="min-w-0 bg-sc-bg p-3">
						<span class="block text-xs text-sc-ink3">{row.name} net return</span>
						<strong class="font-plex-mono text-[18px] font-medium text-sc-ink">{signed(row.leg.net_pct, '%')}</strong>
						<span class="block text-xs">{sample(row.leg)}</span>
					</div>
				{/each}
				<div class="min-w-0 bg-sc-raise p-3">
					<span class="block text-xs">Filtered − control</span>
					<strong class="font-plex-mono text-[18px] font-medium text-sc-ink">{signed(result.difference_pp, ' pp')}</strong>
					<span class="block text-xs">Percentage points</span>
				</div>
			</div>
			<p class="text-xs text-sc-ink3">Later period at normal costs · Selection ends {timestamp(result.selection_end)} · {count(result.preview_trials)} preview trials{#if result.simulation_count} · {count(result.simulation_count)} simulations{/if}</p>
			{#if result.proposed.marked_open == null || result.control.marked_open == null}
				<p class="text-xs text-sc-ink3">These records may include positions still open at period end. Separate counts are unavailable.</p>
			{:else}
				<p class="text-xs text-sc-ink3">Net return includes open positions valued at the last close of each period. Only closed trades count toward the minimum sample.</p>
			{/if}
			{#if result.summary !== mission.summary}<p>{result.summary}</p>{/if}
		{/if}
		{#if experiment.reason && experiment.reason !== mission.reason && experiment.reason !== mission.stop_reason}
			<p>{label(experiment.reason)}</p>
		{/if}
		<dl class="grid min-w-0 gap-x-3 gap-y-1 sm:grid-cols-[auto_minmax(0,1fr)]">
			<dt class="text-sc-ink3">Claim</dt><dd>{experiment.claim}</dd>
			<dt class="text-sc-ink3">Control</dt><dd>{experiment.control}</dd>
			{#if declaration}
				<dt class="text-sc-ink3">Primary test</dt>
				<dd>{declaration.primary_outcome}</dd>
				{#if setting}
					<dt class="text-sc-ink3">Required gain</dt><dd>At least {measure(declaration.minimum_gain, '%')} more in every pair.</dd>
				{/if}
				<dt class="text-sc-ink3">Minimum sample</dt><dd>{declaration.sample}</dd>
				<dt class="text-sc-ink3">Alternative explanation</dt><dd>{declaration.alternative}</dd>
			{:else if !setting}
				<dt class="text-sc-ink3">Minimum sample</dt><dd>{count(experiment.minimum_trades)} closed trades per leg</dd>
			{/if}
			<dt class="text-sc-ink3">Cutoff</dt><dd>{experiment.cutoff ? timestamp(experiment.cutoff) : 'Awaiting declaration'}</dd>
		</dl>
		{#if !setting}
			<p class="text-xs text-sc-ink3">The earlier period and doubled costs are diagnostic only. This comparison makes no claim about statistical significance or future performance.</p>
		{/if}
		{#if result && result.subject !== 'setting' && result.measurements}
			<details class="min-w-0 border-t border-sc-line pt-2 text-xs">
				<summary class="cursor-pointer py-1 text-sc-accent">Diagnostic comparisons</summary>
				<p class="my-1 text-sc-ink3">The cost check doubles fees and slippage. Funding stays unchanged.</p>
				{#each diagnostics as [description, scenario, period]}
					{@const legs = result.measurements[scenario]}
					<p class="mt-2 font-medium text-sc-ink">{description}</p>
					<p>Filtered · {signed(legs.proposed[period].net_pct, '%')} · {sample(legs.proposed[period])}</p>
					<p>Control · {signed(legs.control[period].net_pct, '%')} · {sample(legs.control[period])}</p>
				{/each}
			</details>
		{/if}
		<details class="min-w-0 border-t border-sc-line pt-2 text-xs">
			<summary class="cursor-pointer py-1 text-sc-accent">Plan and evidence · {experiment.evidence.length} references</summary>
			{#if experiment.plan_digest}
				<FrozenPlan {experiment} {onDenied} />
			{/if}
			<dl class="mt-2 grid min-w-0 gap-1">
				<dt>Experiment</dt><dd class="font-plex-mono text-sc-ink">{experiment.id}</dd>
				{#if experiment.parent_id}<dt>Previous experiment</dt><dd class="font-plex-mono text-sc-ink">{experiment.parent_id}</dd>{/if}
				{#if experiment.authored_at}<dt>Authored</dt><dd>{timestamp(experiment.authored_at)}</dd>{/if}
				{#if experiment.frozen_at}<dt>Frozen</dt><dd>{timestamp(experiment.frozen_at)}</dd>{/if}
				<dt>Hypothesis</dt><dd class="font-plex-mono text-sc-ink">{experiment.hypothesis_id}</dd>
				<dt>Plan digest</dt><dd class="font-plex-mono text-sc-ink">{experiment.plan_digest ?? 'Not frozen'}</dd>
				<dt>Rule digest</dt><dd class="font-plex-mono text-sc-ink">{mission.rule_digest}</dd>
			</dl>
			<ul class="mt-2 divide-y divide-sc-line">
				{#each experiment.evidence as item, index}
					<li class="scroll-mt-20 py-2" id={item.id ? 'evidence-' + experiment.id + '-' + item.id : undefined} tabindex="-1">
						{#if item.id}Evidence {index + 1} · {/if}
						{label(item.kind)} · {label(item.visibility)}{#if item.as_of} · {timestamp(item.as_of)}{/if}
						{#if item.scenario && item.leg}
							<p class="font-medium text-sc-ink">{label(item.scenario)} · {label(item.leg)}</p>
							{#if result?.subject === 'setting'}
								{@const receipt = result.previews?.find(entry => entry.preview_id === item.reference)}
								{#if receipt}
									{#each [receipt.baseline, receipt.variant] as side}
										<p>{count(side.effective_limit)} at once · {count(side.valid)} valid in {count(side.elapsed_min ?? null)} minutes · {money(side.cost_per_valid_microusd)} per valid result · {side.scan_p95_ms ?? 'Unavailable'} ms scan delay</p>
									{/each}
									<p>Restored limit · {count(receipt.restored_limit)}</p>
								{/if}
							{:else if result}
								{@const receipt = result.previews?.find(entry => entry.preview_id === item.reference)}
								{#if receipt}
									<p>Earlier · {signed(receipt.early.net_pct, '%')} · {sample(receipt.early)}</p>
									<p>Later · {signed(receipt.later.net_pct, '%')} · {sample(receipt.later)}</p>
								{/if}
							{/if}
						{/if}
						<span class="block font-plex-mono text-sc-ink">{item.reference}</span>
						{#if item.id}<span class="block font-plex-mono text-sc-ink3">{item.id}</span>{/if}
						{#if item.missing_reason}<span class="block text-[#e7b24a]">{item.missing_reason}</span>{/if}
					</li>
				{/each}
			</ul>
		</details>
		{#if experiment.schema_version === 2 && experiment.state === 'closed' && result && experiment.plan_digest}
			{#key experiment.plan_digest}
				<ExperimentReview {experiment} {refreshToken} {onDenied} {onReviewActivity} enabled={reviewEnabled}
					reviewVersion={reviewVersions?.[experiment.id]}
					locked={reviewLocked || (!!reviewOwner && reviewOwner !== experiment.id)} />
			{/key}
		{/if}
	</section>
{/each}

<section class="terminal-card min-w-0 divide-y divide-sc-line" aria-label="Limits and usage">
	<header class="flex flex-wrap items-baseline justify-between gap-1 px-4 py-3">
		<h4 class="text-[14px] font-semibold text-sc-ink">Limits and usage</h4>
		<p class="text-xs">Deadline · {timestamp(limits.deadline)}</p>
	</header>
	{#each balances as row}
		{@const left = [row.cap, row.used, row.pending].every(Number.isSafeInteger) ? row.cap - row.used - row.pending : NaN}
		<div class="grid min-w-0 items-baseline gap-1 px-4 py-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,3fr)]">
			<h5 class="font-medium text-sc-ink">{row.name}</h5>
			<dl class="grid min-w-0 grid-cols-2 gap-2 sm:grid-cols-4">
				{#each Object.entries({ Used: row.used, Pending: row.pending, Available: Math.max(0, left), Limit: row.cap }) as [name, value]}
					<div class="min-w-0">
						<dt class="text-xs text-sc-ink3">{name}</dt>
						<dd class="font-plex-mono text-sc-ink">{row.format(value)}</dd>
					</div>
				{/each}
			</dl>
			{#if left < 0}
				<p class="text-[#e7b24a] sm:col-span-2">{row.format(-left)} over the limit including pending use.</p>
			{/if}
		</div>
	{/each}
	<p class="px-4 py-3 text-xs text-sc-ink3">{mission.subject === 'portfolio' ? 'Passive observation. No model calls or queued work.' : providerSummary(fixtureTokens)}</p>
	{#each mission.reservations as item (item.id)}
		<div class="grid min-w-0 gap-1 px-4 py-3 text-xs">
			<div class="flex flex-wrap items-baseline justify-between gap-2 text-sc-ink">
				<span>{label(item.route)} · {label(item.state)}</span>
				{#if unavailable.has(item.task_id)}
					<span>{taskDisplayId(item.task_id)} · {unavailable.get(item.task_id)}</span>
				{:else}
					<a class="text-sc-accent hover:underline" href={taskHref({ id: item.task_id }, missionHref(mission.id))}>{taskDisplayId(item.task_id)}</a>
				{/if}
			</div>
			<span>Reserved up to {count(item.max_tokens)} tokens · {money(item.max_cost_microusd)}</span>
			<span>Settled tokens · {count(item.settled_tokens)} &nbsp; Settled cost · {money(item.settled_microusd)}</span>
			{#if item.provenance}<span>Cost basis · {label(item.provenance)}</span>{/if}
			{#if item.requested_at}<span>Reserved · {timestamp(item.requested_at)}</span>{/if}
			{#if item.settled_at}<span>Settled · {timestamp(item.settled_at)}</span>{/if}
			<span class="font-plex-mono text-sc-ink3">{item.id}</span>
			{#if item.reason}<p class="text-[#e7b24a]">{item.reason}</p>{/if}
			{#if item.state === 'held' && item.can_reconcile === false}
				<p class="text-[#e7b24a]">No provider receipt has arrived. The allowance stays reserved.</p>
			{:else if item.state === 'overrun' || item.state === 'conflict'}
				<p class="text-[#e7b24a]">This charge requires review. Automatic reconciliation is unavailable.</p>
			{:else if canReconcile && item.can_reconcile !== false && reviewStates.has(item.state)}
				<button type="button" class="terminal-button min-h-10 justify-self-start" on:click={() => onReconcile(item.id)}>Reconcile usage</button>
			{/if}
		</div>
	{/each}
</section>

<section class="terminal-card min-w-0 px-4 py-3" aria-label="Attempts">
	<h4 class="text-[14px] font-semibold text-sc-ink">Attempts · {mission.attempts.length}</h4>
	<ul class="mt-1 divide-y divide-sc-line">
		{#each mission.attempts as attempt (attempt.id)}
			<li class="grid min-w-0 gap-1 py-2">
				<div class="flex flex-wrap items-baseline justify-between gap-2">
					<p>{label(attempt.step)} · Attempt {attempt.attempt_number} · {label(attempt.status)}</p>
					{#if attempt.missing_reason}
						<p class="text-[#e7b24a]">{attempt.task_display_id || taskDisplayId(attempt.task_id)} · {attempt.missing_reason}</p>
					{:else}
						<a class="text-sc-accent hover:underline" href={taskHref({ id: attempt.task_id, display_id: attempt.task_display_id }, missionHref(mission.id))}>
							Open run {attempt.task_display_id || taskDisplayId(attempt.task_id)} →
						</a>
					{/if}
				</div>
				{#if attempt.experiment_id && revisions.has(attempt.experiment_id)}
					<a class="justify-self-start text-xs text-sc-accent hover:underline" href={'#experiment-' + attempt.experiment_id}>Experiment revision {revisions.get(attempt.experiment_id)}</a>
				{/if}
				{#if attempt.started_at}
					<p class="text-xs text-sc-ink3">
						{timestamp(attempt.started_at)}{#if attempt.ended_at} to {timestamp(attempt.ended_at)}{/if}
					</p>
				{/if}
				{#if attempt.failure_class}<p class="text-[#e7b24a]">{label(attempt.failure_class)}</p>{/if}
			</li>
		{:else}
			<li class="pt-1 text-xs text-sc-ink3">{mission.subject === 'portfolio' ? 'No worker is needed.' : 'No work has started.'}</li>
		{/each}
	</ul>
</section>
