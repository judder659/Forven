<script lang="ts">
	import type { ForvenNotification } from '$lib/api';
	import { getExecutionCheck } from '$lib/api/executionCheck';
	import { explainCheck } from '$lib/utils/executionCheck';

	export let item: ForvenNotification;

	function isStrategyId(value: unknown): value is string {
		return typeof value === 'string' && /^[\w-]+$/.test(value);
	}

	function entryStrategy(event: ForvenNotification): string | null {
		const { strategy_id, action } = event.metadata ?? {};
		if (event.event_type === 'trade_blocked') return isStrategyId(strategy_id) ? strategy_id : null;
		if (event.event_type !== 'trade_failed') return null;
		if (action) {
			if (action !== 'open' && action !== 'open_queue') return null;
			return isStrategyId(strategy_id) ? strategy_id : null;
		}
		// Older scanner alerts stored the strategy and action only in the dedupe key.
		return /^trade_failed:(S\d+):open(?:_queue)?:[^:]*$/.exec(event.dedupe_key ?? '')?.[1] ?? null;
	}

	$: body = item.body?.trim() === item.summary?.trim() ? null : item.body;
	$: strategy = entryStrategy(item);
	$: costStrategy = ['live_cost_held', 'probation_cost_held'].includes(item.event_type)
		&& isStrategyId(item.metadata?.strategy_id) ? item.metadata.strategy_id : null;
	// Mounted only on expansion. A settings check cannot clear a trading restriction.
	$: check = strategy ? getExecutionCheck(strategy) : null;
	$: newlyOver = item.event_type === 'execution_quality' && Array.isArray(item.metadata?.new)
		? item.metadata.new.filter(isStrategyId) : [];
</script>

{#if body || item.delivery_error || strategy || costStrategy || newlyOver.length || item.event_type === 'live_engine_review'}
	<div class="mt-3 ml-5 border-l border-sc-line pl-4 space-y-2 text-[12px] text-sc-ink2">
		{#if body}
			<div class="whitespace-pre-wrap break-words">{body}</div>
		{/if}
		{#if item.event_type === 'live_engine_review'}
			<a class="underline hover:text-sc-ink" href="/pipeline#live-engine-review">Review live engine replays in Operations</a>
		{/if}
		{#if costStrategy}
			<a class="underline hover:text-sc-ink" href={`/lab/strategy/${encodeURIComponent(costStrategy)}#probation`}>
				Review netted costs for {costStrategy}
			</a>
		{/if}
		{#if strategy && check}
			<a class="underline hover:text-sc-ink" href={`/lab/strategy/${encodeURIComponent(strategy)}#probation`}>
				Review execution settings for {strategy}
			</a>
			{#await check}
				<p role="status">Checking execution settings…</p>
			{:then result}
				{#if result.strategy_id !== strategy}
					<p>Execution check unavailable.</p>
				{:else if result.executable === false && result.executing}
					{@const explanation = explainCheck(result)}
					<p><strong class="text-yellow-400">{explanation.title}.</strong> {explanation.body}</p>
					{#if result.kind === 'protective_stop_missing'}
						<p>{explanation.fix}</p>
					{/if}
				{:else if result.executable === true}
					<p>Settings match the validated strategy. Other trading restrictions may still apply.</p>
				{:else if result.kind === 'not_executing'}
					<p>This strategy is no longer in an execution stage.</p>
				{:else}
					<p>Execution check unavailable.</p>
				{/if}
			{:catch}
				<p>Execution check unavailable. Reopen this alert to retry.</p>
			{/await}
		{/if}
		{#if newlyOver.length}
			<div class="flex flex-wrap gap-x-3 gap-y-1">
				<span>Newly over budget</span>
				{#each newlyOver as id}
					<a class="underline hover:text-sc-ink" href={`/lab/strategy/${encodeURIComponent(id)}`}>{id}</a>
				{/each}
			</div>
		{/if}
		{#if item.delivery_error}
			<div class="text-red-400 break-all">Delivery error · {item.delivery_error}</div>
		{/if}
	</div>
{/if}
