<script lang="ts">
	import type { MainnetStudy } from '$lib/api/mainnetResearch';
	import { timestamp } from './missions/display';

	export let study: MainnetStudy;
	export let current = false;

	const labels = {
		waiting: 'Waiting for a fresh week',
		persisted: 'Issue repeated',
		not_repeated: 'Issue did not repeat',
		unresolved: 'Inconclusive',
	};
	const coverageLabels = { ...labels, persisted: 'Coverage still incomplete', not_repeated: 'Coverage target met' };
	$: receipts = study.key === 'live:receipts';
	$: coverage = receipts || study.key === 'paper:coverage';
	$: title = receipts ? (current ? 'Receipt study' : 'Saved receipt study')
		: coverage ? (current ? 'Paper coverage study' : 'Saved paper coverage study')
		: (current ? 'Paper study' : 'Saved paper study');
	const format = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero' });
	const points = (n: number) => Number.isFinite(n) ? format.format(n * 100) + ' pp' : 'Unavailable';
</script>

<details class="mt-2 min-w-0 border-t border-sc-line pt-2 [overflow-wrap:anywhere]">
	<summary class="cursor-pointer text-sc-ink">
		{title} · {study.title}
		<span class="text-sc-ink3"> · {(coverage ? coverageLabels : labels)[study.state] ?? 'Unconfirmed'}{#if current && study.state === 'waiting'} · Due {timestamp(study.due_at)}{/if}</span>
	</summary>
	<div class="mt-2 grid gap-2 rounded bg-sc-panel2 px-3 py-2">
		<p class="font-medium text-sc-ink">{study.conclusion}</p>
		<dl class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
			<dt class="text-sc-ink3">Control</dt><dd>{study.control}</dd>
			<dt class="text-sc-ink3">Test</dt><dd>{study.test}</dd>
			<dt class="text-sc-ink3">Evidence</dt><dd>{study.evidence}</dd>
			<dt class="text-sc-ink3">Started</dt><dd>{timestamp(study.started_at)}</dd>
			<dt class="text-sc-ink3">Follow-up</dt><dd>{timestamp(study.due_at)}</dd>
		</dl>
		{#if coverage}
			<p class="text-sc-ink3">Coverage measures {receipts ? 'verified receipts for matched live closes' : 'complete paper measurements for the same strategies'}. It cannot establish strategy quality.</p>
		{:else if study.options.length}
			<p class="text-sc-ink3">Net return change in percentage points versus keeping all strategies. The first two weeks identified the issue. The third week tested it.</p>
			{#each study.options as option}
				<div class="grid gap-1 border-t border-sc-line pt-2">
					<p class="font-medium text-sc-ink">
						Without
						{#each option.remove as id, index}
							{#if index} and {/if}
							<a class="underline" href={'/lab/strategy/' + encodeURIComponent(id)}>{id}</a>
						{/each}
						{#if option.review} · Candidate for independent review{/if}
					</p>
					<div class="flex flex-wrap gap-x-5 gap-y-1 font-plex-mono">
						<span>Week 1 {points(option.deltas[0])}</span>
						<span>Week 2 {points(option.deltas[1])}</span>
						<span>Follow-up {points(option.deltas[2])}</span>
					</div>
					<p class="text-sc-ink3">Lowest change with one day omitted {points(option.minimum_without_one_day)} · Largest drawdown change {points(option.drawdown_change_max)} · Coverage lost {option.lost_coverage.join(', ') || 'None'}</p>
				</div>
			{/each}
		{/if}
		{#if !coverage}
			<p class="text-sc-ink3">
				Studies are advisory. Strategies still need validation, paper trading and probation before live graduation.
				<a class="underline hover:text-sc-ink" href="/pipeline">View operations</a>
			</p>
		{/if}
	</div>
</details>
