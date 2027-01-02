<script lang="ts">
	/** Live: wallets, the risk budget, regime stances and coin/side overlaps. Paper: the books and regimes. */
	import type { ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet } from '$lib/api/dashboard';
	import type { DeskMode } from '$lib/api/desk';
	import { humanRegime } from '$lib/utils/tradingDesk/describe';
	import { cap1, fmtPct, fmtUsd, num, toneClass } from '$lib/utils/tradingDesk/format';
	import { exposureOf, liveBudget } from '$lib/utils/tradingDesk/portfolio';
	import type { DeskRow } from '$lib/utils/tradingDesk/rows';

	export let mode: DeskMode;
	export let readOnly = false;
	export let fleet: LiveFleet | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let rows: DeskRow[] = [];

	$: budget = risk?.portfolio_budget_live ?? null;
	$: sharedPool = budget?.shared_pool ?? null;
	$: poolActive = Boolean(sharedPool?.active || budget?.allocator === 'pool');
	$: coinStressEntries = Object.entries(sharedPool?.per_coin_stress ?? {});
	$: books = budget?.available === false ? {} : budget?.per_book ?? {};
	$: wallets = fleet?.capacity?.wallets ?? [];
	$: limitsPct = budget?.limits_pct ?? {};
	$: equity = budget?.equity_available === false ? null : num(budget?.equity_usd);
	$: tradeCap = num(limitsPct.live_hard_max_per_trade_risk_pct);
	$: assetCap = num(limitsPct.live_max_asset_exposure_pct);
	$: groupCap = num(limitsPct.live_max_group_exposure_pct);
	$: missingStops = num(budget?.stops_missing);
	$: ({ used: riskUsed, limit: riskLimit } = liveBudget(risk));
	$: emergUsed = budget?.available === false || budget?.equity_available === false || sharedPool?.stress_error
		? null : num(sharedPool?.emergency_risk_used_usd ?? sharedPool?.adverse_stop_stress_usd);
	$: emergLimit = num(sharedPool?.emergency_risk_limit_usd);
	$: gate = risk?.regime_gate ?? null;
	$: threshold = num(gate?.min_confidence);
	$: liquidity = risk?.liquidity_guard_live?.limits ?? {};
	$: overlaps = (() => {
		const groups = new Map<string, { coin: string; sides: string[]; ids: Set<string> }>();
		for (const conflict of fleet?.capacity?.conflicts ?? []) {
			const key = `${conflict.coin}:${conflict.sides.join('/')}`;
			const group = groups.get(key) ?? { coin: conflict.coin, sides: conflict.sides, ids: new Set<string>() };
			conflict.strategy_ids.forEach((id) => group.ids.add(id));
			groups.set(key, group);
		}
		return [...groups.values()];
	})();
	$: sortedBooks = [...rows].sort((a, b) => (num(a.session.capital) ?? 0) - (num(b.session.capital) ?? 0));

	const heading = 'text-[13px] font-semibold text-sc-ink';
</script>

<div class="grid lg:grid-cols-3" data-testid="desk-risk">
	{#if mode === 'live'}
		<section class="grid min-w-0 content-start gap-2.5 border-b border-sc-line p-3 lg:border-b-0 lg:border-r">
			{#if readOnly}
				<h3 class={heading}>Shared capital</h3>
				<p class="text-[12px] text-sc-ink2">The main wallet holds the net position for each asset. Exchange details shows the current positions and orders.</p>
				<p class="text-[12px] text-sc-ink3">The strategy records below use the capital recorded when each trade ran. No new allocations are active.</p>
			{:else}
			<h3 class={heading}>Wallets</h3>
			{#each wallets as wallet}
				{@const used = num(books[wallet.wallet]?.margin_usd)}
				{@const capacity = num(wallet.capacity_usd)}
				<div class="grid gap-1">
					<div class="flex justify-between gap-2 text-[12px]"><span class="text-sc-ink2">{cap1(wallet.wallet)} wallet · {wallet.sides.join(', ')}</span><b class="font-plex-mono font-medium text-sc-ink">{fmtUsd(wallet.equity_usd)}</b></div>
					{#if used !== null && capacity !== null && capacity > 0}
						<div class="relative h-2.5 overflow-hidden rounded-sm bg-sc-line2" title="Margin in use against wallet capacity">
							<i class="absolute inset-y-0 left-0 bg-sc-ink2" style={`width:${Math.min(100, (used / capacity) * 100)}%`}></i>
							{#if wallet.worst_case_margin_usd != null}<span class="absolute -bottom-0.5 -top-0.5 w-0.5 bg-[#e7b24a]" style={`left:${Math.min(99, (wallet.worst_case_margin_usd / capacity) * 100)}%`} title={`If every ${wallet.wallet} strategy opened at once`}></span>{/if}
						</div>
					{/if}
					<div class="flex justify-between gap-2 text-[11.5px] text-sc-ink3"><span>{used === null ? 'Unknown' : fmtUsd(used)} margin used of {capacity === null ? 'unknown' : fmtUsd(capacity)}</span>{#if wallet.worst_case_margin_usd != null}<span>all at once {fmtUsd(wallet.worst_case_margin_usd)}</span>{/if}</div>
				</div>
			{:else}
				<p class="text-[12px] text-sc-ink3">Wallet figures are not available.</p>
			{/each}
			{#if poolActive}
				<p class="text-[12px] text-sc-ink3">Shared capital · {sharedPool?.sender === 'scanner' ? 'Scanner sender' : sharedPool?.sender === 'dedicated' ? 'Dedicated sender' : 'Sender unknown'} · {fmtUsd(sharedPool?.sizing_basis_usd)} sizing basis. Capital is shared when signals arrive.</p>
			{:else if fleet?.capacity?.netting}
				<p class="text-[12px] text-sc-ink3">Shared coins is on: live positions share coins and draw on slots rather than reserving margin for every strategy at once.</p>
			{:else}
				<p class="text-[12px] text-sc-ink3">The amber tick is the margin needed if every strategy on that side opened at once.{wallets.every((wallet) => wallet.over_capacity === false && wallet.worst_case_margin_usd != null && wallet.capacity_usd != null) && wallets.length ? ' Every wallet fits it today.' : ''}</p>
			{/if}
			{/if}
		</section>
		<section class="grid min-w-0 content-start gap-2.5 border-b border-sc-line p-3 lg:border-b-0 lg:border-r">
			<h3 class={heading}>{readOnly ? 'Strategy risk limits' : 'Risk budget'}</h3>
			<div class="grid gap-1">
				<div class="flex justify-between gap-2 text-[12px]"><span class="text-sc-ink2">{poolActive ? 'Normal stop risk (strategy stops + costs)' : 'Open risk, if every stop hits'}</span><b class="font-plex-mono font-medium text-sc-ink">{riskUsed === null ? 'Unknown' : fmtUsd(riskUsed)} of {fmtUsd(riskLimit)}</b></div>
				<div class="relative h-2.5 overflow-hidden rounded-sm bg-sc-line2"><i class="absolute inset-y-0 left-0 bg-emerald-500/80" style={`width:${riskLimit && riskUsed !== null ? Math.min(100, (riskUsed / riskLimit) * 100) : 0}%`}></i></div>
			</div>
			{#if poolActive && sharedPool}
				<div class="grid gap-1">
					<div class="flex justify-between gap-2 text-[12px]"><span class="text-sc-ink2">Emergency crash ceiling ({fmtPct(sharedPool.gap_pct, 1, false)} gap + {fmtPct(sharedPool.adverse_stop_slip_pct, 1, false)} slip)</span><b class="font-plex-mono font-medium text-amber-200">{emergUsed === null ? 'Unknown' : fmtUsd(emergUsed)} of {fmtUsd(emergLimit)}</b></div>
					<div class="relative h-2.5 overflow-hidden rounded-sm bg-sc-line2"><i class="absolute inset-y-0 left-0 bg-amber-400/80" style={`width:${emergLimit && emergUsed !== null ? Math.min(100, (emergUsed / emergLimit) * 100) : 0}%`}></i></div>
				</div>
			{/if}
			{#if !budget || budget.available === false}
				<p class="text-[12px] text-amber-300">Current limits unavailable.</p>
			{:else}
			{#if tradeCap === null || assetCap === null || groupCap === null}
				<p class="text-[12px] text-amber-300">Some current limits are unavailable.</p>
			{/if}
			<ul class="grid gap-1.5 text-[12px] text-sc-ink2">
				<li>Per trade, hard cap: <b class="font-medium text-sc-ink">{fmtPct(tradeCap, 2, false)}</b> of equity{equity !== null && tradeCap !== null ? ` (${fmtUsd((equity * tradeCap) / 100)})` : ''}</li>
				<li>One asset: <b class="font-medium text-sc-ink">{fmtPct(assetCap, 2, false)}</b> of equity · one group: <b class="font-medium text-sc-ink">{fmtPct(groupCap, 2, false)}</b></li>
				<li>Positions without a stop: <b class="font-medium text-sc-ink">{missingStops ?? 'Unknown'}</b></li>
				{#if poolActive && sharedPool}
					<li>Shared pool sizing basis: <b class="font-medium text-sc-ink">{fmtUsd(sharedPool.sizing_basis_usd)}</b> ({fmtPct(sharedPool.sizing_share_pct, 1, false)}) · per-coin normal <b class="font-medium text-sc-ink">{fmtUsd(sharedPool.coin_risk_limit_usd)}</b> ({fmtPct(sharedPool.max_coin_risk_pct, 2, false)}) · emergency <b class="font-medium text-sc-ink">{fmtUsd(sharedPool.outage_coin_risk_limit_usd)}</b> ({fmtPct(sharedPool.max_outage_coin_risk_pct, 2, false)})</li>
					<li>{#if sharedPool.normal_room_usd != null}Normal room <b>{fmtUsd(sharedPool.normal_room_usd)}</b> · Emergency room <b>{fmtUsd(sharedPool.emergency_room_usd ?? sharedPool.stress_room_usd)}</b> · limited by {sharedPool.limiting_budget ?? 'an unreported budget'}.{:else}Loss allowance unavailable. {sharedPool.stress_error ?? 'Waiting for current account limits.'}{/if}</li>
                    {#if sharedPool.decisions?.length}
                        <li>
                            <details>
                                <summary class="cursor-pointer text-sc-ink">Recent order timing</summary>
                                <p class="my-1">Times run from signal to acknowledgement and from submission to verified stop. Positive slippage is worse than the reference.</p>
                                {#each sharedPool.decisions as d}
                                    <div class="border-t border-sc-line py-1.5">
                                        <b>{d.asset} · {d.strategy_id}</b>
                                        {#if d.state === 'local_refusal'}
                                            · Refused before submission{d.signal_expired ? ' · Signal expired' : ' · Duplicate protected'}
                                        {:else if d.state === 'acknowledged'}
                                            · {d.signal_to_ack_s == null ? 'Unknown delay' : (d.signal_to_ack_s / 60).toFixed(1) + ' min to ack'}
                                            · <span class:text-amber-300={d.send_to_stop_s == null || d.send_to_stop_s > 10}>{d.send_to_stop_s == null ? 'Stop timing unknown' : d.send_to_stop_s.toFixed(1) + 's to stop'}</span>
                                            · {d.reference_bps ?? '—'} bps
                                        {:else}
                                            · {d.state.replaceAll('_',' ')}
                                        {/if}
                                    </div>
                                {/each}
                            </details>
                        </li>
                    {/if}
					{#if coinStressEntries.length > 0}
						<li class="pt-0.5">
							<div class="text-[11px] text-sc-ink3 mb-1">Per-coin open risk &amp; stress</div>
							<div class="grid gap-1 font-plex-mono text-[11px]">
								{#each coinStressEntries as [coin, c]}
									<div class="flex items-center justify-between gap-2">
										<span class="text-sc-ink">{coin}{#if c.has_opposing_legs} <span class="text-amber-300">(hedged)</span>{/if}</span>
										<span class="text-sc-ink2">stop {fmtUsd(c.forward_risk_usd)} · gap {fmtUsd(c.outage_stress_usd)} · slip {fmtUsd(c.adverse_stop_stress_usd)}</span>
									</div>
								{/each}
							</div>
						</li>
					{/if}
				{:else if !readOnly}
					<li>Capital slice per strategy: <b class="font-medium text-sc-ink">{fmtUsd(budget?.capital_slice?.slice_usd)}</b> ({budget?.capital_slice?.cohort_size ?? '—'} live)</li>
				{/if}
				{#if liquidity.live_min_daily_volume_usd}
					<li>Liquidity guard: daily volume over <b class="font-medium text-sc-ink">{fmtUsd(liquidity.live_min_daily_volume_usd, { digits: 0 })}</b>, spread under <b class="font-medium text-sc-ink">{liquidity.live_max_spread_bps ?? '—'} bps</b>, at most <b class="font-medium text-sc-ink">{fmtPct(liquidity.live_max_book_participation_pct, 0, false)}</b> of the book</li>
				{/if}
			</ul>
			{/if}
		</section>
	{:else}
		<section class="grid min-w-0 content-start gap-2 border-b border-sc-line p-3 lg:col-span-2 lg:border-b-0 lg:border-r">
			<h3 class={heading}>Paper books</h3>
			<p class="text-[12px] text-sc-ink3">Each paper strategy trades its own simulated book. Books are independent: no wallet netting and no shared margin.</p>
			<div class="overflow-x-auto">
				<table class="w-full border-collapse text-[12px]">
					<thead>
						<tr class="font-plex-cond text-[11px] uppercase tracking-[0.06em] text-sc-ink3">
							<th class="px-2 py-1.5 text-left font-medium">Strategy</th><th class="px-2 py-1.5 text-right font-medium">Book</th><th class="px-2 py-1.5 text-right font-medium">Since start</th><th class="px-2 py-1.5 text-right font-medium">Open legs</th><th class="px-2 py-1.5 text-right font-medium">Open P&amp;L</th><th class="px-2 py-1.5 text-right font-medium">Risk at stops</th>
						</tr>
					</thead>
					<tbody class="font-plex-mono tabular-nums">
						{#each sortedBooks as row (row.session.id)}
							{@const start = num(row.session.initial_capital)}
							{@const capital = num(row.session.capital)}
							{@const atRisk = exposureOf([row])?.toStops ?? null}
							{@const change = capital !== null && start !== null && start > 0 ? ((capital - start) / start) * 100 : null}
							<tr class="border-t border-sc-line">
								<td class="px-2 py-1.5 text-left font-sans">{row.sid}</td>
								<td class="px-2 py-1.5 text-right">{fmtUsd(capital, { digits: 0 })}</td>
								<td class={`px-2 py-1.5 text-right ${toneClass(change)}`}>{fmtPct(change, 1)}</td>
								<td class="px-2 py-1.5 text-right">{row.legs.length}</td>
								<td class={`px-2 py-1.5 text-right ${toneClass(row.openPnl)}`}>{row.legs.length ? fmtUsd(row.openPnl, { signed: true }) : '—'}</td>
								<td class="px-2 py-1.5 text-right">{atRisk !== null ? fmtUsd(atRisk) : '—'}{#if atRisk !== null && capital && capital > 0} · {fmtPct((atRisk / capital) * 100, 1, false)}{/if}</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		</section>
	{/if}
	<section class="grid min-w-0 content-start gap-2.5 p-3">
		<h3 class={heading}>Regime{mode === 'live' ? ' and overlap' : ''}</h3>
		{#each gate?.stances ?? [] as stance}
			{@const confidence = num(stance.confidence)}
			<div class="grid grid-cols-[40px_minmax(0,1fr)_44px] items-center gap-2 text-[12px]">
				<b class="font-plex-mono font-medium text-sc-ink">{stance.asset}</b>
				<div>
					<div class="text-sc-ink2">{cap1(humanRegime(stance.regime))}</div>
					{#if confidence !== null && threshold !== null}
						<div class="relative h-1.5 overflow-hidden rounded bg-sc-line2">
							<i class="absolute inset-y-0 left-0 bg-sc-ink2" style={`width:${confidence * 100}%`}></i>
							<b class="absolute -bottom-0.5 -top-0.5 w-0.5 bg-sc-ink" style={`left:${threshold * 100}%`}></b>
						</div>
					{/if}
				</div>
				<span class="text-right font-plex-mono text-sc-ink3">{fmtPct(confidence === null ? null : confidence * 100, 0, false)}</span>
			</div>
		{:else}
			<p class="text-[12px] text-sc-ink3">{gate ? 'No regime stances yet.' : 'Regime data unavailable.'}</p>
		{/each}
		{#if gate}
			<p class="text-[12px] text-sc-ink3">Gate mode: {gate.mode}. {#if threshold === null}Confidence threshold unavailable.{:else}The white tick marks the {fmtPct(threshold * 100, 0, false)} confidence threshold.{/if}</p>
		{/if}
		{#if mode === 'live' && !readOnly && overlaps.length}
			<ul class="grid gap-1.5 text-[12px] text-sc-ink2">
				{#each overlaps as overlap}
					<li><b class="font-medium text-sc-ink">{overlap.coin} {overlap.sides.join('/')}</b>: {[...overlap.ids].join(', ')} refuse each other's entries (one live strategy per coin and side).</li>
				{/each}
			</ul>
		{/if}
	</section>
</div>
