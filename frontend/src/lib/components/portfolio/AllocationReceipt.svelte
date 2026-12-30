<script lang="ts">
	import { onMount } from 'svelte';
	import TradeTiming from './TradeTiming.svelte';
	import QuoteTimeline from './QuoteTimeline.svelte';
	import { getReceipt, portfolioError, type EvaluationMode, type Receipt } from '$lib/api/portfolio';
	import { label, nextStep, price, receiptLink, stamp, units, usd, utcStamp, viewLink, width } from './display';

	export let decisionId: string;
	export let mode: EvaluationMode;
	export let scopeId: string | undefined;
	export let linkParams: Record<string, string> = {};
	export let closeHref: string;

	let value: Receipt | null = null;
	let error = '';
	let mounted = false;
	let request = 0;
	async function load() {
		const serial = ++request;
		error = '';
		try {
			const data = await getReceipt(decisionId, linkParams.run_id);
			if (!mounted || request !== serial) return;
			if (data.decision.decision_id !== decisionId || data.mode !== mode
				|| (scopeId && data.scope_id !== scopeId) || (linkParams.run_id && data.run_id !== linkParams.run_id)) {
				error = 'This receipt belongs to a different portfolio or simulation.';
				return;
			}
			value = data;
		} catch (e) {
			if (mounted && request === serial) error = portfolioError(e);
		}
	}
	onMount(() => {
		mounted = true;
		void load();
		return () => { mounted = false; };
	});
	$: row = value?.decision;
	$: minimumSkip = row?.mode === 'observe' && row.outcome === 'skipped' && !row.trade_id
		&& !value?.current_trade && row.approved_units == null && row.filled_units == null
		&& ['below_minimum', 'zero_after_rounding'].includes(row.reasons[0]);
	$: authorization = value?.current_trade?.authorization;
	$: order = value?.current_trade?.entry;
	$: simulated = mode === 'observe' ? null : value?.simulated_execution;
	$: noOrder = minimumSkip || simulated?.state === 'no_order';
	$: noFill = simulated?.state === 'refused' || simulated?.state === 'unfilled';
	$: timeLabel = mode === 'observe' ? stamp : utcStamp;
	$: largest = Math.max(Number(row?.minimum_units ?? 0), Number(row?.full_units ?? 0),
		Number(row?.approved_units ?? 0), Number(simulated?.filled_units ?? 0), 0);
	$: sizes = [
		['Full request', row?.full_units], ['Stage allowance', row?.stage_units],
		['After rounding', row?.fitted_units ?? row?.rounded_units], ['Venue minimum', row?.minimum_units],
		[row?.mode === 'observe' ? 'Approved' : 'Proposed only', row?.approved_units],
		[simulated ? 'Simulated fill' : 'Filled at capture', simulated ? simulated.filled_units : row?.filled_units ?? order?.filled_units]
	];
	$: exactSizes = sizes.filter(([, amount]) => units(amount).endsWith('…'));
	$: stats = [
		['Capital reference', usd(row?.reference_usd ?? value?.intent?.reference_usd)],
		['Full risk', usd(row?.full_risk_usd ?? value?.intent?.full_risk_usd)], ['Stage risk', usd(row?.stage_risk_usd)],
		['Minimum risk', usd(row?.minimum_risk_usd)], [noOrder ? 'Price bound' : 'Limit price', price(order?.limit ?? authorization?.price_limit ?? row?.worst_price)],
		['Stop', price(authorization?.stop ?? row?.rounded_stop)], [row?.fitted_units != null ? 'Risk after rounding' : 'Risk at size', usd(row?.fitted_risk_usd ?? row?.risk_usd)], ['Margin', usd(row?.margin_usd)],
		['Fill price', noOrder ? 'No order' : noFill ? 'No fill' : price(simulated ? simulated.fill_price : row?.fill_price ?? order?.fill_price)], ['Rank', row?.rank ?? 'Unranked']
	];
</script>

<aside id="allocation-receipt" tabindex="-1" aria-label="Pinned allocation receipt" class="min-w-0 space-y-3 rounded-md border border-sc-line2 bg-sc-panel2 p-3 text-xs text-sc-ink2 [overflow-wrap:anywhere]" data-testid="allocation-receipt">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h4 class="text-[14px] font-semibold text-sc-ink">Pinned receipt</h4>
		<a class="inline-flex min-h-8 items-center text-sc-accent hover:underline" href={closeHref}>Close receipt</a>
	</div>
	{#if error}
		<p role="alert">{error} <button class="min-h-9 text-sc-accent underline" on:click={load}>Retry</button></p>
	{:else if value && row}
		<div>
			<p class="text-[15px] font-semibold text-sc-ink">{row.strategy_id} · {row.side} {row.asset}</p>
			<p class="mt-1">{label(value.mode)} · {value.snapshot.scope.network} · {label(row.stage)} {row.stage_pct ? row.stage_pct + '%' : ''}</p>
			<p>{timeLabel(value.as_of_ms)} · {value.complete ? 'Complete scan' : 'Incomplete scan'}</p>
		</div>
		<div class="border-l-2 border-sc-accent pl-2.5 leading-5">
			<b class="text-sc-ink">{label(row.outcome)}{row.reasons.length ? ' · ' + row.reasons.map(label).join(' · ') : ''}</b>
			{#if ['skipped','held','pending'].includes(row.outcome)}
				<p>{nextStep(row.reasons[0])}</p>
			{:else if simulated && row.outcome === 'proposed'}
				<p data-testid="simulated-execution">
					{#if simulated.state === 'partial'}
						Partial fill · {units(simulated.filled_units)} of {units(row.approved_units)} units
					{:else if simulated.state === 'filled'}
						Filled · {units(simulated.filled_units)} units
					{:else if simulated.state === 'refused'}
						Order refused · No fill
					{:else if simulated.state === 'unfilled'}
						Submitted · No fill
					{:else if noOrder}
						Held before submission · No order
					{:else}
						Fill unverified · Check the execution events
					{/if}
				</p>
				<p>Simulation only. No real funds were reserved.</p>
			{:else if row.outcome === 'proposed'}
				<p>Simulated allocation. No real funds were reserved.</p>
			{/if}
		</div>
		{#if minimumSkip && row.lot_check && row.minimum_gap_units != null && Number(row.minimum_gap_units) > 0}
			<p class="rounded border border-sc-line bg-sc-panel p-2 leading-5" data-testid="size-gap">
				<b class="text-sc-ink">{label(row.lot_check)}.</b>
				{units(row.fitted_units)} units fit after rounding. The minimum is {units(row.minimum_units)}.
				The gap is {units(row.minimum_gap_units)} units{#if row.minimum_gap_usd != null}, or {usd(row.minimum_gap_usd)} in additional price risk to the stop{/if}.
				This signal was skipped.
			</p>
		{:else if minimumSkip && row.lot_check && row.lot_check_source === 'legacy_quantities'}
			<p class="rounded border border-sc-line bg-sc-panel p-2 leading-5" data-testid="legacy-size-check">
				<b class="text-sc-ink">{label(row.lot_check)}.</b>
				The saved quantities show a minimum of {units(row.minimum_units)} units.
				This earlier receipt has no final rounded size.
			</p>
		{/if}
		<dl class="space-y-2 tabular-nums">
			{#each sizes as [name, amount]}
				<div class="grid grid-cols-[minmax(0,8rem)_1fr_minmax(4rem,auto)] items-center gap-2">
					<dt>{name}</dt>
					<dd aria-hidden="true" class="h-1.5 overflow-hidden rounded-sm bg-sc-line2">
						{#if amount != null}<div class="h-full {name === 'Venue minimum' ? 'bg-amber-400' : 'bg-sc-accent'}" style:width={width(amount, largest)}></div>{/if}
					</dd>
					<dd class="text-right text-sc-ink" title={amount ?? undefined}>
						{(minimumSkip && (name === 'Approved' || name === 'Filled at capture')) || (noOrder && name === 'Simulated fill') ? 'No order' : units(amount)}
					</dd>
				</div>
			{/each}
		</dl>
		{#if exactSizes.length}
			<details>
				<summary class="min-h-8 cursor-pointer text-sc-accent">Exact quantities</summary>
				<dl class="space-y-2">
					{#each exactSizes as [name, amount]}
						<div><dt>{name}</dt><dd class="font-plex-mono text-sc-ink">{amount}</dd></div>
					{/each}
				</dl>
			</details>
		{/if}
		<dl class="grid grid-cols-2 gap-x-3 gap-y-2 border-t border-sc-line pt-3">
			{#each stats as [name, amount]}
				<div><dt>{name}</dt><dd class="text-[13px] font-medium tabular-nums text-sc-ink">{amount}</dd></div>
			{/each}
		</dl>
		{#if value.intent?.profile_revision}
			<div class="border-t border-sc-line pt-2 leading-5">
				<h5 class="font-semibold text-sc-ink">{label(value.intent.sizing_mode)} sizing</h5>
				<p>Incumbent reference {usd(value.intent.legacy_reference_usd)} · Recalculated reference {usd(value.intent.reference_usd)} · Margin already used {usd(value.intent.occupied_usd)}</p>
				{#if value.intent.sizing_mode === 'kelly'}<p>{value.intent.closed_count} completed returns in the sizing window.</p>{/if}
			</div>
		{/if}
		{#if value.competitors.length}
			<div class="border-t border-sc-line pt-2">
				<p class="font-semibold text-sc-ink">Higher-priority allocations</p>
				{#each value.competitors as other}
					<a class="inline-flex min-h-10 items-center text-sc-accent hover:underline" href={receiptLink(other.decision_id, linkParams)}>{other.strategy_id} · {label(other.outcome)} →</a>
				{/each}
			</div>
		{/if}
		{#if row.constraints?.length}
			<details>
				<summary class="min-h-8 cursor-pointer text-sc-accent">Quantity ceilings</summary>
				{#each row.constraints as [key, amount]}<p class="flex flex-wrap justify-between gap-2 py-1"><span>{label(key)}</span><b>{amount}</b></p>{/each}
			</details>
		{/if}
		{#if value.current_trade}
			<div class="border-t border-sc-line pt-2 leading-5">
				<h5 class="font-semibold text-sc-ink">Trade {row.trade_id} · {value.current_trade.status}</h5>
				<p>{value.current_trade.pending ? 'Pending reconciliation' : 'Linked trade at lookup'} · Entry {usd(value.current_trade.entry_price)} · Exit {usd(value.current_trade.exit_price)}</p>
				{#if authorization}
					<p>Authorized {authorization.units} at a worst price of {usd(authorization.worst_price)} · Maximum initial stop risk {usd(authorization.reserved_usd)}</p>
					<p>Leverage confirmed {stamp(authorization.confirmed_ms)} · Submission claimed {stamp(authorization.order_claimed_ms)}</p>
					{#if authorization.refused_ms}
						<p class="font-semibold text-sc-ink">Definitive refusal recorded {stamp(authorization.refused_ms)}.</p>
					{:else if authorization.order_claimed_ms && !order?.ack_ms && !value.current_trade?.entry_price}
						<p class="font-semibold text-sc-ink">No recorded acknowledgement. Verify fills before retrying.</p>
					{/if}
				{/if}
				{#if order?.ack_ms || value.current_trade.exits?.length}
					<TradeTiming proof={authorization} exits={value.current_trade.exits ?? []} />
				{/if}
				<p>Submitted {stamp(order?.submitted_ms)} · Acknowledged {stamp(order?.ack_ms)}</p>
				<p>Response {order?.duration_us == null ? 'Unknown' : (order.duration_us / 1000).toFixed(1) + ' ms'} · Quote age {order?.quote_age_ms == null ? 'Unknown' : order.quote_age_ms + ' ms'}</p>
			</div>
		{/if}
		{#if value.current_trade?.stop_changes?.length}
			<details>
				<summary class="min-h-9 cursor-pointer text-sc-accent">Recent stop risk approvals</summary>
				{#each value.current_trade.stop_changes as edit}
					<div class="border-t border-sc-line py-2 leading-5">
						{stamp(edit.at_ms)} · {label(edit.source)}
						<p>Stop {usd(edit.previous_stop)} → {usd(edit.stop)} · {edit.units} units · Mark {usd(edit.mark)}</p>
						<p>Approved risk {usd(edit.risk_usd)}</p>
					</div>
				{/each}
			</details>
		{/if}
		{#if value.market_evidence}
			<QuoteTimeline data={value.market_evidence} observed={value.mode === 'observe'} />
		{/if}
		{#if value.events.length}
			<details open>
				<summary class="min-h-8 cursor-pointer text-sc-accent">Execution events</summary>
				{#each value.events as event}
					<div class="border-t border-sc-line py-1.5">{timeLabel(event.occurred_ms)} · {label(event.kind)}
						{#if typeof event.payload.reason === 'string'}<span> · {label(event.payload.reason)}</span>{/if}
						{#if typeof event.payload.opened_ms === 'number'}<span> · Opened {timeLabel(event.payload.opened_ms)}</span>{/if}
						{#if typeof event.payload.closed_ms === 'number'}<span> · Closed {timeLabel(event.payload.closed_ms)}</span>{/if}
						{#if typeof event.payload.cooldown_end_ms === 'number'}<span> · Cooldown ends {timeLabel(event.payload.cooldown_end_ms)}</span>{/if}
						{#if event.payload.units != null}<span> · {String(event.payload.units)} units</span>{/if}
						{#if event.payload.price != null}<span> @ {price(String(event.payload.price))}</span>{/if}
					</div>
				{/each}
			</details>
		{/if}
		<details>
			<summary class="min-h-9 cursor-pointer text-sc-accent">Versions and immutable IDs</summary>
			<div class="space-y-1 font-plex-mono">
				<p>Decision · {row.decision_id}</p><p>Intent · {row.intent_id}</p>
				<p>Snapshot · {row.snapshot_id}</p><p>Batch · {row.batch_id}</p>
				{#if value.intent?.profile_revision}<p>Profile · {value.intent.profile_revision}</p>{/if}
				{#each sizes as [name, quantity]}<p>{name} · {quantity ?? 'Unknown'}</p>{/each}
				<p>Policy · {value.policy_revision ?? 'Incumbent settings'}</p>
				<p>Source · {row.source} · {row.engine ?? 'Unknown engine'}</p>
			</div>
		</details>
		{#if value.mode === 'observe'}
			<a class="inline-flex min-h-9 items-center text-sc-accent hover:underline" href={'/lab/strategy/' + encodeURIComponent(row.strategy_id) + '#probation'}>Strategy and probation →</a>
		{:else if value.policy}
			<a class="inline-flex min-h-9 items-center text-sc-accent hover:underline" href={viewLink('policy', { decision: row.decision_id, run_id: value.run_id })}>Preview different limits →</a>
		{/if}
	{:else}
		<p role="status">Loading the recorded decision…</p>
	{/if}
</aside>
