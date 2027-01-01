<script lang="ts">
	import type { LiveFill } from '$lib/api/dashboard';
	import { ago, shortDateTime } from '$lib/utils/forge/time';
	import { formatUsd } from '$lib/utils/liveDashboard';
	import { measuredNet } from '$lib/utils/netMeasurement';
	import { buildStrategyHref } from '$lib/utils/strategyLinks';

	export let fills: LiveFill[] = [];
	export let now = Date.now();

	let filter = '';
	$: statuses = [...new Set(fills.map(fill => fill.status))];
	$: if (filter && !statuses.includes(filter)) filter = '';
	$: rows = filter ? fills.filter(fill => fill.status === filter) : fills;

	function reasonLabel(fill: LiveFill): string {
		if (fill.status === 'FAILED') return fill.failure_reason || 'Order failed';
		if (fill.status === 'OPEN') return 'Opened';
		if (fill.status !== 'CLOSED') return '—';
		return (fill.close_reason || 'Closed').replace(/_/g, ' ');
	}
</script>

<section aria-label="Recent live trades" data-testid="recent-fills">
	<header>
		<h2>Recent live trades</h2>
		{#if statuses.length > 1}
			<select aria-label="Filter recent trades by status" bind:value={filter}>
				<option value="">All statuses ({fills.length})</option>
				{#each statuses as status}
					<option value={status}>{status} ({fills.filter(row => row.status === status).length})</option>
				{/each}
			</select>
		{/if}
		<a href="/all-trades">All trades →</a>
	</header>
	{#if fills.length}
		<div class="head" aria-hidden="true">
			<span>Market</span><span>Strategy</span><span>Status</span><span>Reason</span><span>Time</span><span>Net P&amp;L</span>
		</div>
		<ol>
			{#each rows as fill (fill.id)}
				{@const net = fill.status === 'CLOSED' ? measuredNet(fill) : null}
				{@const at = fill.closed_at ?? fill.opened_at}
				{@const bot = fill.strategy_id?.startsWith('bot:')}
				{@const href = bot ? '/bot-factory' : buildStrategyHref(fill.strategy_id, { returnTo: '/' })}
				{@const reason = reasonLabel(fill)}
				<li>
					<div class="market">
						<strong>{fill.asset || '—'}</strong>
						<span class="side" class:negative={fill.direction === 'short'} class:positive={fill.direction === 'long'}>{fill.direction}</span>
					</div>
					<div class="strategy">
						{#if href}
							<a {href}>{fill.strategy_name || (bot ? 'Bot' : fill.strategy_id)}</a>
							{#if fill.strategy_name}<span>{bot ? 'Bot' : fill.strategy_id}</span>{/if}
						{:else}
							{fill.strategy_name || '—'}
						{/if}
					</div>
					<span class="status" data-state={fill.status}>{fill.status}</span>
					<div class="reason">
						{#if reason.length > 80}
							<details><summary>{reason.slice(0, 60)}…</summary><p>{reason}</p></details>
						{:else}
							{reason}
						{/if}
					</div>
					<time title={shortDateTime(at)}>{ago(at, now)}</time>
					<span class="net" class:negative={net !== null && net < 0} class:positive={net !== null && net > 0}>
						{#if fill.status === 'CLOSED'}
							<span class="sr-only">Net P&amp;L </span>{net === null ? 'Unavailable' : formatUsd(net, true)}
						{:else}—{/if}
					</span>
				</li>
			{/each}
		</ol>
	{:else}
		<p class="empty">No live trades yet.</p>
	{/if}
</section>

<style>
	section {
		container-type: inline-size;
		--pad: clamp(14px,1.6vw,20px);
		background: #101824;
		border-radius: 14px;
		border: 1px solid #253146;
		overflow-wrap: anywhere;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		font-variant-numeric: tabular-nums;
	}
	header { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 16px; padding: 15px var(--pad); }
	h2 { font-size: 16px; font-weight: 600; color: #e9f1fe; margin-right: auto; }
	a, summary { color: #8dbfff; cursor: pointer; }
	a:hover, summary:hover { color: #c7e2ff; }
	select { cursor: pointer; border: 1px solid #2b3b53; color: #d4e0ef; background: #0c1420; border-radius: 8px; padding: 7px 10px; max-width: 100%; }
	.head, li {
		display: grid;
		grid-template-columns: 1fr 1.7fr .85fr 2fr .85fr 1fr;
		gap: 14px;
		align-items: center;
		padding: 12px var(--pad);
		border-top: 1px solid #253146;
	}
	.head { padding-block: 9px; font-size: 12px; background: #0d1521; }
	.head span:last-child, .net { text-align: right; }
	li:hover { background: #141f30; }
	li:last-child { border-radius: 0 0 14px 14px; }
	strong, .net { font-size: 14px; color: #e9f1fe; font-weight: 550; }
	.side, .strategy span, time { font-size: 12px; }
	.side { margin-left: 4px; text-transform: capitalize; }
	.strategy span { display: block; }
	.status { justify-self: start; font-size: 11px; font-weight: 550; background: #1d2a3d; padding: 3px 7px; border-radius: 6px; }
	.status[data-state=OPEN] { background: #133530; color: #59dabc; }
	.status[data-state=FAILED] { background: #37232e; color: #ff99a6; }
	.negative { color: #ff99a6; }
	.positive { color: #59dabc; }
	.reason p { margin-top: 6px; white-space: pre-wrap; }
	.empty { border-top: 1px solid #253146; padding: 24px var(--pad); text-align: center; }
	@container (max-width: 790px) {
		.head { display: none; }
		li { grid-template-columns: minmax(0,1fr) minmax(0,1.4fr) minmax(0,1fr); gap: 6px 12px; align-items: start; }
		.status { justify-self: end; }
		.net { grid-area: 2/3; }
		time { grid-area: 2/1; }
	}
	@container (max-width: 510px) {
		select { order: 1; flex-basis: 100%; }
		li { grid-template-columns: minmax(0,1fr) minmax(0,.8fr); }
		.status { grid-area: 1/2; }
		.strategy { grid-area: 2/1; }
		.reason { grid-area: 3/1; }
		.net { grid-area: 2/2; }
		time { grid-area: 3/2; text-align: right; }
	}
</style>
