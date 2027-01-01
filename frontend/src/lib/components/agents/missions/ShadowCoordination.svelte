<script lang="ts">
	import { onDestroy } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import { checkShadowBatch, getShadowQueue, type ShadowQueue } from '$lib/api/researchCoordination';
	import { accessDenied, count, label, missionHref, money, timestamp } from './display';

	export let onDenied: () => void;

	const states = { pending: 'Waiting', leased: 'Checking', failed: 'Failed', delivered: 'Checked' };
	const sources = { mission: 'Mission', observation: 'Paper observation', proposal: 'Paper proposal', signal: 'Operational check' };
	let expanded = false;
	let reading = false;
	let checking = false;
	let revision = 0;
	let queue: ShadowQueue | null = null;
	let issue = '';

	function clear() {
		revision++;
		queue = null;
		reading = false;
		issue = '';
	}

	onDestroy(() => {
		expanded = false;
		clear();
	});

	function toggle() {
		expanded = !expanded;
		if (expanded) void refresh();
		else clear();
	}

	export async function refresh() {
		if (!reading) await load(false);
	}

	async function load(check: boolean) {
		if (!expanded || document.hidden || checking || (check && !queue)) return;
		clear();
		const request = revision;
		checking = check;
		reading = !check;
		try {
			const result = await (check ? checkShadowBatch() : getShadowQueue());
			if (request !== revision || document.hidden) return;
			if (result?.mode !== 'shadow' || !Array.isArray(result.items)) throw new Error();
			queue = result;
		} catch (error) {
			if (request !== revision) return;
			if (accessDenied(error)) return onDenied();
			if (error instanceof ApiError && [404, 503].includes(error.status)) {
				issue = 'Shadow coordination is unavailable. Check the paper profile and pilot settings.';
			} else if (error instanceof ApiError && [408, 409].includes(error.status)) {
				issue = 'The check was interrupted or its inputs changed. Refresh the queue to see which receipts were saved.';
			} else if (error instanceof ApiError && error.status === 423) {
				issue = 'The profile is busy. Refresh the queue before trying again.';
			} else {
				issue = check ? 'Batch result unconfirmed. Refresh the queue before checking another batch.'
					: 'Could not read the shadow queue. Refresh to try again.';
			}
		} finally {
			if (request === revision) reading = false;
			if (check) {
				checking = false;
				// Returning to this panel during a write requires a fresh read only.
				if (request !== revision) void refresh();
			}
		}
	}
</script>

<svelte:document on:visibilitychange={() => document.hidden ? clear() : void refresh()} />
<svelte:window on:focus={() => void refresh()} />

<section class="terminal-card min-w-0" aria-label="Shadow coordination">
	<button type="button" class="flex w-full flex-wrap items-center gap-x-3 gap-y-1 p-3 text-left hover:bg-sc-hover"
		aria-expanded={expanded} aria-label="Shadow coordination" on:click={toggle}>
		<span class="font-semibold text-sc-ink">Shadow coordination</span>
		<span class="text-xs text-sc-ink3">Paper only · No work starts</span>
		<span class="ml-auto text-sc-accent">{expanded ? 'Hide queue' : 'View queue'}</span>
	</button>
	{#if expanded}
		<div class="grid min-w-0 gap-3 border-t border-sc-line p-3">
			<p>Check recorded events, missing local data and the strategy creation queue. Each check saves observations without starting missions, calling models or changing settings.</p>
			<div class="flex flex-wrap items-center gap-2">
				<button class="terminal-button" type="button" disabled={!queue || checking || reading} on:click={() => void load(true)}>Check next batch</button>
				<button class="terminal-button" type="button" disabled={reading || checking} on:click={() => void refresh()}>Refresh queue</button>
				{#if checking || reading}<p role="status">{checking ? 'Checking events…' : 'Reading queue…'}</p>{/if}
			</div>
			{#if issue}<p role="alert" class="text-[#e7b24a]">{issue}</p>{/if}
			{#if queue}
				<dl class="grid grid-cols-2 gap-2 tabular-nums sm:grid-cols-4" aria-live="polite">
					{#each Object.entries(states) as [key, title]}
						<div class="rounded border border-sc-line2 px-3 py-2">
							<dt class="text-xs text-sc-ink3">{title}</dt>
							<dd class="text-base font-semibold text-sc-ink">{count(queue[key as keyof typeof states])}</dd>
						</div>
					{/each}
				</dl>
				{#if queue.clock}
					<div class="grid gap-1 text-xs text-sc-ink3" aria-label="Scheduled shadow checks" role="group">
						{#if queue.clock.last_result}
							<p class={queue.clock.last_result === 'failed' ? 'text-[#e7b24a]' : ''}>Last scheduled check · {label(queue.clock.last_result)} · {timestamp(queue.clock.last_check)}</p>
							{#if queue.clock.next_check}
								<p>Next eligible time · {timestamp(queue.clock.next_check)}. Refresh to check for a new receipt.</p>
							{/if}
						{:else}
							<p>No scheduled checks recorded. The optional five-minute check runs separately.</p>
						{/if}
					</div>
				{/if}
				{#if queue.queue_check}
					<div class="grid gap-1 rounded border border-sc-line2 p-3" role="group" aria-label="Strategy creation queue">
						<h3 class="font-semibold text-sc-ink">Strategy creation queue</h3>
						{#if queue.queue_check.state === 'waiting'}
							<p>Waiting for a matching observation at least five minutes after the first check.</p>
						{:else if queue.queue_check.state === 'stale'}
							<p>These observations are out of date. Check again before drawing conclusions.</p>
						{:else}
							<p>The same condition appeared at least five minutes apart. {queue.queue_check.reason ?? ''}</p>
						{/if}
						<p class="text-xs text-sc-ink3">First seen {timestamp(queue.queue_check.first_at)} · Last checked {timestamp(queue.queue_check.last_at)}</p>
					</div>
				{/if}
				{#if queue.has_more}<p role="status">More history to check. Use the next batch to continue checking events and blocked missions.</p>{/if}
				{#if queue.failed}
					<p class="text-[#e7b24a]">Failed events need review. Checking another batch leaves them on hold.</p>
				{/if}
				{#if queue.items.length}
					<h3 class="font-semibold text-sc-ink">Recent events and shadow decisions</h3>
					<ul class="grid max-h-[26rem] min-w-0 gap-2 overflow-y-auto">
						{#each queue.items as item (item.id)}
							{@const decision = item.decision}
							<li class="grid min-w-0 gap-1 rounded border border-sc-line2 p-3">
								<div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
									<span class="font-medium text-sc-ink">{item.event || sources[item.source]}{item.version ? ' · v' + item.version : ''} · #{item.id}</span>
									<span class="text-xs text-sc-ink3">{timestamp(item.created_at)} · Attempts {count(item.attempts)}</span>
									{#if item.mission_id}
										<a class="text-sc-accent hover:underline" href={missionHref(item.mission_id)}>Open mission {item.mission_id}</a>
									{/if}
								</div>
								{#if decision}
									<p><strong class="text-sc-ink">{label(decision.action)}</strong> · {decision.reason}</p>
									{#if item.source === 'mission'}
										<p class="text-xs tabular-nums text-sc-ink3">Mission snapshot · Spent {money(decision.spent_microusd)} · Reserved {money(decision.reserved_microusd)} · Evidence {count(decision.evidence_count)} · Unresolved {count(decision.unresolved_count)} {decision.unresolved_count === 1 ? 'receipt' : 'receipts'}</p>
									{/if}
								{:else}
									<p>{states[item.state]} · No shadow decision recorded.</p>
								{/if}
							</li>
						{/each}
					</ul>
				{:else}
					<p>No events in the queue. Check a batch to look for missed events.</p>
				{/if}
			{/if}
		</div>
	{/if}
</section>
