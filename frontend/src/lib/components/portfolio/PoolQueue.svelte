<script lang="ts">
	import type { PoolSnapshot } from '$lib/api/pool';
	import { stamp, width } from './display';
	import { eligibleRule, reasonText } from './poolDisplay';

	export let data: PoolSnapshot;
	export let initialSearch = '';
	let search = initialSearch;
	let group = '';
	let count = 12;
	$: queue = data.evidence;
	$: filtered = queue.rows.filter(row => (!group || row.first===group) &&
		[row.strategy,row.name,row.asset].join(' ').toLowerCase().includes(search.toLowerCase().trim()));
</script>

<section class="grid min-w-0 gap-3 border-t border-sc-line pt-4" aria-label="Paper evidence" id="pool-paper" class:scroll-mt-24={!!initialSearch}>
	<header class="flex flex-wrap items-center justify-between gap-2">
		<h3 class="text-base font-semibold text-sc-ink">Paper evidence</h3>
		<span>{queue.current ? 'Last review' : 'Historical or unavailable'} · {stamp(queue.checked_ms)}</span>
	</header>
	{#if !queue.current}
		<p role="status" class="text-amber-300">Current eligibility unknown. This view reads the last saved report and cannot launch a validation.</p>
	{/if}
	{#if queue.count}
		<p>First issue across {queue.count} strategies. Other checks can fail on the same strategy.</p>
		<div class="flex flex-wrap gap-2" aria-label="Filter by first issue">
			<button class="terminal-button min-h-9" aria-pressed={!group} on:click={() => {group='';count=12;}}>All {queue.count}</button>
			{#each Object.entries(queue.partition) as [key,n]}
				<button class="terminal-button min-h-9" aria-pressed={group===key} on:click={() => {group=key;count=12;}}>{reasonText(key)} · {n}</button>
			{/each}
		</div>
		{#if Object.keys(queue.current_robustness).length}
			<p>Robustness for current references · {queue.current_robustness.pass ?? 0} passed · {queue.current_robustness.fail ?? 0} failed · {queue.current_robustness.missing ?? 0} missing</p>
		{/if}
		<input aria-label="Find paper strategy" class="terminal-input min-h-10" placeholder="Search strategy or market" bind:value={search} on:input={() => count=12}/>
		{#each filtered.slice(0,count) as row}
			{@const band = eligibleRule(row)}
			<div class="grid min-w-0 gap-3 border-b border-sc-line pb-3 sm:grid-cols-[1fr_1.3fr_1.3fr]">
				<div class="min-w-0 break-words">
					<a href={'/lab/strategy/'+encodeURIComponent(row.strategy)+'#probation'} class="font-medium text-sc-accent">{row.name}</a> · {row.asset ?? 'Unknown'}
					<div>{reasonText(row.first)}</div>
				</div>
				<div>
					<div>Recorded matches · {row.matched ?? '—'} of {row.need ?? '—'}</div>
					<div class="my-1 h-1.5 overflow-hidden rounded-full bg-sc-line2" aria-hidden="true">
						<div class="h-full bg-sc-accent" style:width={width(row.matched,row.need)}></div>
					</div>
					{#if row.frozen_policy}
						<p class="text-xs">Frozen {row.frozen_policy} review · {row.tracked_trips} of {row.target_trips ?? '—'} settled · {row.target_days ?? '—'} days required</p>
						{#if !row.monitoring_current}<span class="text-amber-300">Monitoring gap</span>{/if}
						{#if row.result}<p class="text-xs break-all">Result {row.result}</p>{/if}
						{#if Object.keys(row.excluded ?? {}).length}
							<details class="text-xs">
								<summary>Excluded cycles</summary>
								{#each Object.entries(row.excluded ?? {}) as [code,n]}
									<p>{reasonText(code)} · {n}</p>
								{/each}
							</details>
						{/if}
					{:else if band}
						<span class="text-xs">Sandbox {band} target · {data.policy[band].trips} closes + {data.policy[band].days} verified days</span>
					{:else}<span class="text-xs">Pace unknown</span>{/if}
					<p class="text-xs">Monitored hours · {row.observed_ms===null?'Unknown':(row.observed_ms/3600000).toFixed(1)}</p>
				</div>
				<div class="min-w-0 break-words">
					{reasonText(row.action)}
					{#if row.holds.length}
						<details><summary class="min-h-8 cursor-pointer text-sc-accent">{row.holds.length} check{row.holds.length===1?'':'s'} to review</summary>
							<ul>{#each row.holds as hold}<li>{reasonText(hold)}</li>{/each}</ul>
						</details>
					{/if}
				</div>
			</div>
		{/each}
		{#if !filtered.length}<p role="status">No strategies match these filters.</p>{/if}
		{#if count<filtered.length}<button class="terminal-button min-h-10" on:click={() => count+=24}>Show more · {filtered.length-count} remaining</button>{/if}
	{:else}
		<p>No saved paper decisions are available. A missing report tells us nothing about profitability.</p>
	{/if}
</section>
