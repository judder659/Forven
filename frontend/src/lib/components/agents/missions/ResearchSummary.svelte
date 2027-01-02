<script lang="ts">
	import type { ResearchReport, WorkerCandidate } from '$lib/api/researchPolicy';
	import { recallTarget } from '$lib/utils/navigationLinks';
	import { count, label, money, timestamp } from './display';

	export let report: ResearchReport;
	export let disabled: boolean;
	export let reviewWorker: (worker: WorkerCandidate, enabled: boolean, preference: number) => void;
	$: week = report.week;
	$: contributions = week.contributions;
	$: planning = report.planning;
</script>

<section class="grid gap-2 rounded-md border border-sc-line p-3" aria-label="Weekly research report">
	<h3 class="font-semibold text-sc-ink">Weekly research report</h3>
	<p class="text-xs text-sc-ink3">Decisions since {timestamp(week.since)} · Paper and simulated results only</p>
	{#if report.policy.coordinator === 'runtime'}
		<p>Scheduled checks use the paper runtime after startup recovery. An active grant is required.</p>
	{/if}
	{#if report.last_check}
		<p>Last scheduled attempt · {timestamp(report.last_check.checked_at)} · Policy v{report.last_check.version}.
			{report.last_check.reason ?? 'No completion receipt. Check the runner before assuming it is active.'}</p>
	{:else}
		<p>No scheduled attempt recorded. {report.policy.coordinator === 'runtime'
			? 'Check the runtime and grant if you expected a check.'
			: 'The offline runner starts separately.'}</p>
	{/if}
	<dl class="grid grid-cols-2 gap-2 sm:grid-cols-4">
		{#each [['Decisions', week.decisions], ['Started', week.started], ['Completed', week.completed], ['Held', week.held]] as [title, n]}
			<div class="rounded border border-sc-line2 px-2 py-1">
				<dt class="text-xs text-sc-ink3">{title}</dt>
				<dd class="text-base font-semibold text-sc-ink">{count(Number(n))}</dd>
			</div>
		{/each}
	</dl>
	{#if week.truncated}<p class="text-[#e7b24a]">Partial decision history. Cost per outcome is unavailable.</p>{/if}
	<p>{count(week.verified)} verified conclusive comparisons among {count(week.completed)} completed missions.
		{#if week.inconclusive != null && week.unverified != null}
			{count(week.inconclusive)} inconclusive · {count(week.unverified)} unverified.
		{/if}
	</p>
	<p>Settled · {week.settled_microusd == null ? 'Unavailable' : money(week.settled_microusd)} ·
		Tokens · {week.tokens == null ? 'Unavailable' : count(week.tokens)} ·
		Reserved {money(week.reserved_microusd)} · {count(week.unresolved)} unresolved.
		{#if week.receipt_holds}Includes {count(week.receipt_holds)} on receipt hold.{/if}
	</p>
	<p>Cost per verified comparison · {week.unresolved || !week.verified || week.settled_microusd == null || week.truncated
		? 'Unavailable' : money(Math.round(week.settled_microusd / week.verified))}</p>
	{#if week.forward}
		<p>Paper results recorded this week · {count(week.forward.persisted)} repeated · {count(week.forward.not_repeated)} did not repeat · {count(week.forward.unresolved)} unresolved · {count(week.forward.unverified)} unverified.
			{#if week.forward.truncated}Partial results only. {/if}These checks can come from earlier decisions.</p>
	{/if}
	{#if contributions && week.started}
		<details class="min-w-0">
			<summary class="cursor-pointer text-sc-ink">Worker contributions · {count(contributions.covered)} of {count(week.started)} {week.started === 1 ? 'start' : 'starts'} attributed</summary>
			<p class="mt-2 text-xs text-sc-ink3">Small, selected samples grouped by assignment and recorded configuration. Paper observations mature separately. Planning calls are excluded.</p>
			{#if contributions.truncated || contributions.unattributed}
				<p class="text-[#e7b24a]">Partial coverage.
					{#if contributions.truncated}Only recent starts were checked.{/if}
					{#if contributions.unattributed}Missing assignment records · {count(contributions.unattributed)}.{/if}
				</p>
			{/if}
			{#each contributions.items as group (group.sources[0].decision_id)}
				<div class="mt-3 grid min-w-0 gap-1 border-l-2 border-sc-line2 pl-2 [overflow-wrap:anywhere]">
					<p class="font-medium text-sc-ink">{group.agent_id} · {label(group.operation)} · {label(group.scope)}</p>
					<p>Assignments completed · {count(group.completed)} of {count(group.assignments)} · {count(group.pending)} pending · {count(group.held)} held · {count(group.stopped)} stopped</p>
					{#if group.operation === 'comparison'}
						<p>Task attempts · {count(group.attempts)} total · {count(group.failed_attempts)} failed.
							Failures include operational interruptions such as timeouts, worker errors and lost or expired leases.
							Negative comparisons are counted separately.</p>
						<p>Comparisons · {count(group.verified)} verified including {count(group.negative)} negative · {count(group.inconclusive)} inconclusive · {count(group.unverified)} unverified</p>
						<p>{group.route && group.model ? group.route + ' / ' + group.model : 'No verified route'} · Settled calls {count(group.calls)} · Assignments with unresolved usage {count(group.unresolved)}</p>
						<p>Worker spend · {group.settled_microusd == null ? 'Unavailable' : money(group.settled_microusd)} · Per verified comparison · {group.settled_microusd == null || !group.verified || contributions.truncated || contributions.unattributed || week.unresolved
							? 'Unavailable' : money(Math.round(group.settled_microusd / group.verified))}</p>
					{:else}
						<p>Local paper observation without a model call.</p>
					{/if}
					<details class="min-w-0 text-xs text-sc-ink3">
						<summary class="cursor-pointer">Assignment v{group.version} · Binding v{group.binding_version} · Configuration {group.configuration_digest.slice(0, 12)} · Source decisions</summary>
						<p>Identity {group.identity}</p>
						<p>Configuration {group.configuration_digest}</p>
						{#each group.sources as source (source.decision_id)}
							{@const href = recallTarget('decisions', String(source.brain_id))}
							<p>Decision {source.decision_id}
								{#if href}<a class="text-sc-accent underline" href={href}>Open Brain record #{source.brain_id}</a>{/if}
							</p>
						{/each}
					</details>
				</div>
			{/each}
		</details>
	{/if}
	<p class="text-xs text-sc-ink3">This selected sample cannot establish independent review or justify a change to the portfolio.</p>
</section>
<details class="grid min-w-0 rounded-md border border-sc-line p-3">
	<summary class="cursor-pointer font-medium text-sc-ink">Worker eligibility and planning costs</summary>
	<div class="mt-3 grid min-w-0 gap-3">
		<p>Planning · {report.route.reason} Recordings stay separate from mission costs.</p>
		<p>Planning history · {money(planning.settled_microusd)} settled · {money(planning.reserved_microusd)} reserved ·
			{count(planning.unresolved)} unresolved · {count(planning.overruns)} overruns · {count(planning.fallbacks)} fallbacks across {count(planning.attempts)} attempts.</p>
		{#if report.calls?.length}
			<details class="min-w-0">
				<summary class="cursor-pointer text-sc-ink">Recent planning receipts</summary>
				{#each report.calls as call (call.id)}
					<div class="mt-2 grid gap-1 border-l-2 border-sc-line2 pl-2 text-xs">
						<p>{timestamp(call.requested_at)} · {label(call.state)}{call.reason ? ' · ' + label(call.reason) : ''}</p>
						<p>Decision {call.decision_id} · Policy v{call.policy_version}</p>
						<p>Worker {call.worker_identity} · Revision {call.worker_revision}</p>
						<p>Route {call.route_id} · {label(call.destination)} · Price {call.price_version} · Fallbacks {count(call.fallback_count)}</p>
						<p>Ceiling {money(call.max_microusd)} / {count(call.max_tokens)} tokens · Settled {money(call.settled_microusd)} / {count(call.settled_tokens)} tokens</p>
					</div>
				{/each}
			</details>
		{/if}
		<p>Binding allows local paper evidence checks only. Lower preference numbers go first.</p>
		{#each [report.research, report.comparison] as selection}
			<details class="min-w-0">
				<summary class="cursor-pointer text-sc-ink">{label(selection.operation)} · {selection.selected || selection.reason || 'Unavailable'}</summary>
				{#each selection.candidates as worker (worker.identity + ':' + worker.binding_version + ':' + worker.agent_id)}
					<div class="mt-2 grid min-w-0 gap-1 border-l-2 border-sc-line2 pl-2">
						<p>{worker.agent_id} · {worker.eligible ? 'Eligible' : worker.reason}</p>
						{#if selection.operation === 'research' && worker.bindable && worker.identity}
							<form class="flex flex-wrap items-end gap-2" on:submit|preventDefault={event => {
								const fields = new FormData(event.currentTarget);
								reviewWorker(worker, fields.has('enabled'), Number(fields.get('preference')));
							}}>
								<label class="flex min-h-9 items-center gap-2">
									<input type="checkbox" name="enabled" checked={worker.bound} {disabled} /> Allow {worker.agent_id}
								</label>
								<label class="grid gap-1">Preference
									<input class="terminal-input w-24" type="number" name="preference" required min="0" max="1000" value={worker.preference} {disabled} />
								</label>
								<button type="submit" class="terminal-button" {disabled}>Review assignment</button>
							</form>
						{/if}
					</div>
				{/each}
			</details>
		{/each}
	</div>
</details>
