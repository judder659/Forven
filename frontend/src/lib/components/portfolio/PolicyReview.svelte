<script lang="ts">
	import { onMount } from 'svelte';
	import { getDecisions, getReceipt, portfolioError, previewLimits, type Allocation, type Preview, type Receipt } from '$lib/api/portfolio';
	import { label, receiptLink, stamp, usd, viewLink } from './display';

	export let decisionId: string;
	export let runId: string | undefined;
	let selected: Receipt | null = null;
	let before: Allocation[] = [];
	let result: Preview | null = null;
	let perOrder = '';
	let total = '';
	let error = '';
	let busy = false;
	let generation = 0;
	onMount(() => {
		if (decisionId) void open();
		return () => { generation++; };
	});
	async function open() {
		const serial = ++generation;
		busy = true;
		try {
			const info = await getReceipt(decisionId, runId);
			if (serial !== generation || !info.policy) return;
			const page = await getDecisions({ run_id: info.run_id, mode: info.mode, batch_id: info.decision.batch_id, limit: 100 });
			if (serial !== generation) return;
			selected = info;
			before = page.items;
			total = info.policy.total_usd;
			perOrder = info.policy.per_order_usd;
		} catch (err) { if (serial === generation) error = portfolioError(err); }
		finally { if (serial === generation) busy = false; }
	}
	async function evaluate() {
		if (!selected || busy) return;
		const serial = ++generation;
		busy = true;
		error = '';
		result = null;
		try {
			const next = await previewLimits(selected, total, perOrder);
			if (serial === generation) result = next;
		} catch (err) { if (serial === generation) error = portfolioError(err); }
		finally { if (serial === generation) busy = false; }
	}
</script>
<div class="grid min-w-0 gap-3 p-4 text-sm text-sc-ink2">
	<h3 class="font-semibold text-sc-ink">Policy review · Simulation only</h3>
	<p>Strict sizing keeps the original strategy and stage limits. A venue minimum can veto a size. The portfolio manager has no live order authority.</p>
	{#if error}<p role="alert">{error}</p>{/if}
	{#if selected?.policy}
		<p class="text-xs [overflow-wrap:anywhere]">Recorded {stamp(selected.as_of_ms)} · Revision {selected.policy_revision} · {label(selected.policy.ranking)} priority · Slot check {selected.policy.require_slots ? 'on' : 'off'}</p>
		<form class="flex flex-wrap items-end gap-3" on:submit|preventDefault={evaluate} on:input={() => result = null}>
			<label class="grid min-w-0 gap-1 text-xs">Stop budget in USD · {usd(selected.policy.total_usd)} recorded
				<input class="min-h-10 rounded border border-sc-line bg-sc-panel2 px-2" type="text" inputmode="decimal" required bind:value={total} disabled={busy} />
			</label>
			<label class="grid min-w-0 gap-1 text-xs">Per order in USD · {usd(selected.policy.per_order_usd)} recorded
				<input class="min-h-10 rounded border border-sc-line bg-sc-panel2 px-2" type="text" inputmode="decimal" required bind:value={perOrder} disabled={busy} />
			</label>
			<button class="min-h-10 rounded bg-sc-raise px-4 font-semibold text-sc-ink" disabled={busy}>Preview limits</button>
		</form>
		<p class="text-xs">Applies to the selected historical batch only. Open positions, protective orders and current settings stay unchanged.</p>
		{#if result}
			<p role="status">{usd(result.risk_usd)} proposed · {result.counts.proposed ?? 0} eligible · {result.counts.skipped ?? 0} skipped · {result.counts.held ?? 0} held</p>
			<table class="w-full table-fixed text-right text-xs">
				<thead><tr><th class="text-left">Strategy</th><th>Prior units</th><th>Draft units</th><th>Draft risk</th><th>Reason</th></tr></thead>
				<tbody>
					{#each result.items as item}
						{@const old = before.find(b => b.intent_id === item.intent_id)}
						<tr class="border-t border-sc-line [overflow-wrap:anywhere]">
							<th class="py-2 text-left">{item.strategy_id}</th>
							<td>{old?.approved_units ?? 'Unknown'}</td><td>{item.approved_units}</td><td>{usd(item.risk_usd)}</td>
							<td>{item.reasons.map(label).join(' · ') || label(item.outcome)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		{/if}
		<a href={receiptLink(decisionId, { mode: selected.mode, run_id: selected.run_id })} class="text-sc-accent hover:underline">Return to the recorded allocation →</a>
	{:else if !busy}
		<p>Choose a simulated decision to test other limits against the same inputs.</p>
		<a href={viewLink('replay')} class="text-sc-accent hover:underline">Open replays →</a>
	{/if}
	{#if busy}<p role="status">Reading sealed inputs…</p>{/if}
</div>
