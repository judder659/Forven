<script lang="ts">
	import { onMount } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import { getEngineReview, approveEngineReview, retryEngineReplay, type EngineReview } from '$lib/api/engineReview';
	import { createPoller } from '$lib/utils/polling';

	let data: EngineReview | null = null;
	let busy = false;
	let reviewing = false;
	let confirmation = '';
	let issue = '';
	let message = '';
	$: items = data?.items ?? [];
	$: matched = items.filter(i => i.status === 'matched').length;
	$: held = items.filter(i => i.status === 'held').length;
	$: canApprove = Boolean(matched && data?.review_id && !data.hold && data.network && matched + held === items.length);

	function reportDate(value: string | null): string {
		const date = new Date(value || '');
		return Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : 'Date unavailable';
	}

	function percent(value: number | null): string {
		return value == null || !Number.isFinite(value) ? 'Unavailable' : `${(value * 100).toFixed(2)}%`;
	}

	async function refresh() {
		if (busy) return;
		busy = true;
		try {
			data = await getEngineReview();
			issue = '';
		} catch (error) {
			data = null;
			confirmation = '';
			reviewing = false;
			issue = error instanceof ApiError && (error.status === 401 || error.status === 403)
				? 'Operator access is required for live engine reviews. Check your access keys and retry.'
				: 'Live engine reviews are unavailable. Check the backend connection.';
		} finally {
			busy = false;
		}
	}

	async function submit(id?: string, attempt?: string) {
		if (busy || !data) return;
		const token = data.review_id;
		busy = true;
		message = '';
		try {
			if (id && attempt) {
				await retryEngineReplay(id, attempt);
				message = `Queued a new replay for ${id}.`;
			} else if (reviewing && canApprove && token && confirmation === 'RENEW LIVE') {
				const response = await approveEngineReview(token, confirmation);
				message = `Renewed ${response.approved} live approvals for engine v${data.engine_version}. Check Live Trades after the next execution scan.`;
			}
		} catch (err) {
			message = err instanceof Error ? err.message : 'The request could not be confirmed. Review the latest status.';
		} finally {
			confirmation = '';
			reviewing = false;
			busy = false;
			await refresh();
		}
	}

	onMount(() => {
		const poller = createPoller(() => { if (!reviewing) return refresh(); }, 30_000);
		poller.start();
		return () => poller.stop();
	});
</script>

<section id="live-engine-review" aria-label="Live engine review"
	class="scroll-mt-4 space-y-3 text-xs text-sc-ink2 {items.length ? 'rounded-md border border-sc-line2 bg-sc-panel p-4' : ''}">
	{#if message}<p role="status" class="text-sc-ink">{message}</p>{/if}
	{#if issue}
		<p role="alert" class="text-amber-300">{issue} <button class="underline" disabled={busy} on:click={refresh}>Retry</button></p>
	{:else if !data}
		<p>Checking live engine replays…</p>
	{:else if !items.length}
		<p>No shared-pool engine replays are awaiting review.</p>
	{:else}
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h2 class="text-sm font-semibold text-sc-ink">Live engine review · v{data.engine_version}</h2>
			<span>{matched} matched · {items.length - matched - held} pending · {held} held</span>
		</div>
		<p>New entries stay blocked until approval. Only identical trades, settings, costs and performance qualify for group approval.</p>
		{#if data.hold}<p class="text-amber-300">{data.hold}</p>{/if}
		{#if reviewing}
			<p>Updates are paused during review. Close and refresh to check the latest results.</p>
			<ul class="max-h-96 divide-y divide-sc-line overflow-y-auto">
				{#each items as item (item.strategy_id)}
					<li class="space-y-1 py-2 [overflow-wrap:anywhere]">
						<div class="flex flex-wrap items-center gap-2">
							<a class="font-semibold text-sc-ink underline" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}#probation`}>{item.strategy_id}</a>
							<span>v{item.previous_version} → v{data.engine_version} · {item.status}</span>
							{#if item.attempt && (item.status === 'held' || item.status === 'matched')}
								<button class="ml-auto underline" disabled={busy} on:click={() => submit(item.strategy_id, item.attempt)}>Replay again</button>
							{/if}
						</div>
						{#if item.status === 'matched'}
							<p><a class="underline" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}?resultId=${encodeURIComponent(item.previous_result_id)}`}>Previous report</a>
								{item.previous_result_id} · {reportDate(item.previous_created_at)}</p>
							<p><a class="underline" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}?resultId=${encodeURIComponent(item.result_id)}`}>Replay report</a>
								{item.result_id} · {reportDate(item.created_at)}</p>
							<p>{item.symbol} · {item.timeframe} · {item.start_date?.slice(0, 10)} to {item.end_date?.slice(0, 10)} · {item.trades} trades</p>
							<p>Return {percent(item.total_return_pct)} · Drawdown {percent(item.max_drawdown_pct)} · {item.leverage}× · {item.fee_bps} bps fees · {item.slippage_bps} bps slippage · Funding {item.funding_complete ? 'verified' : 'unverified'}</p>
							{#each item.warnings as warning}<p class="text-amber-300">{warning}</p>{/each}
						{:else}
							{#if item.result_id}
								<a class="underline" href={`/lab/strategy/${encodeURIComponent(item.strategy_id)}?resultId=${encodeURIComponent(item.result_id)}`}>Replay report</a>
							{/if}
							{#if item.reason}<p class="text-amber-300">{item.reason}</p>{/if}
						{/if}
					</li>
				{/each}
			</ul>
			{#if canApprove}
				<p class="text-amber-300">Approving {matched} matched strategies on {data.network} renews their execution baselines and current shared-pool permissions. Real orders can resume when other checks pass. Held strategies are excluded.</p>
				<label class="flex flex-wrap items-center gap-2">Type RENEW LIVE to confirm
					<input autocomplete="off" class="rounded border border-sc-line2 bg-sc-panel2 px-2 py-1 text-sc-ink" bind:value={confirmation} disabled={busy} />
				</label>
				<button class="rounded border border-sc-line2 px-3 py-2 text-sc-ink disabled:opacity-50" disabled={busy || confirmation !== 'RENEW LIVE'} on:click={() => submit()}>Approve {matched} matched strategies</button>
			{/if}
			<button disabled={busy} class="ml-2 underline" on:click={() => { reviewing = false; confirmation = ''; void refresh(); }}>Close and refresh</button>
		{:else}
			<button disabled={busy} class="rounded border border-sc-line2 px-3 py-2 text-sc-ink" on:click={() => reviewing = true}>Review live replays</button>
		{/if}
	{/if}
</section>
