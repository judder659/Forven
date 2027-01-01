<script lang="ts">
	/**
	 * Live: the real Hyperliquid account (equity, today, open P&L, realized, drawdown,
	 * risk in use, margin). Paper: the simulated books, one per strategy; paper
	 * dollars are never added to live dollars and are never called equity.
	 */
	import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet, LiveRealizedWindow } from '$lib/api/dashboard';
	import type { DeskMode } from '$lib/api/desk';
	import type { PaperTradingSession } from '$lib/api/paper';
	import { coverageNote, measuredNet } from '$lib/utils/netMeasurement';
	import { exchangeEquity } from '$lib/utils/tradingDesk/gates';
	import { ago, fmtPct, fmtUsd, num, toneClass } from '$lib/utils/tradingDesk/format';

	import { createEventDispatcher } from 'svelte';
	import DeskIcon from './DeskIcon.svelte';
	import DeskSparkline from './DeskSparkline.svelte';
	import { liveBudget } from '$lib/utils/tradingDesk/portfolio';

	const dispatch = createEventDispatcher<{ inspect: 'portfolio' | 'positions' | 'risk' | 'execution' }>();
	export let stops: number | null = null;
	export let compact = false;
	export let history: {time:number; value:number}[] = [];
	export let mode: DeskMode;
	export let readOnly = false;
	export let dashboard: ForvenDashboardResponse | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let fleet: LiveFleet | null = null;
	export let sessions: PaperTradingSession[] = [];
	export let incompleteBooks = false;
	export let openPnl: number | null = 0;
	export let pendingEntries = 0;
	export let openLegs = 0;
	export let openLong = 0;
	export let openShort = 0;
	/** Paper: dollars lost if every open stop filled, and the largest share of one book. */
	export let riskAtStops: number | null = 0;
	export let maxBookRiskPct: number | null = null;
	export let now = Date.now();

	const label = 'font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3';
	const tile = 'grid min-w-0 content-start gap-1 border-b border-r border-sc-line px-3.5 py-2.5';
	const big = 'whitespace-nowrap text-[20px] font-medium tracking-tight';

	$: realized = fleet?.realized ?? null;
	$: month = realized?.['30d'];
	$: monthIssue = windowIssue(month);
	$: account = dashboard?.account ?? null;
	$: equity = account?.source === 'paper' ? num(account.accountValue) : exchangeEquity(dashboard, now);
	$: dayStart = num(dashboard?.daily_risk?.start_equity);
	$: today = equity !== null && dayStart ? equity - dayStart : null;
	$: todayPct = today !== null && dayStart ? (today / dayStart) * 100 : null;
	$: dayLimitPct = num(risk?.limits?.daily_loss_limit) === null ? null : Number(risk?.limits?.daily_loss_limit) * 100;
	$: lossUsed = todayPct !== null && todayPct < 0 ? Math.abs(todayPct) : 0;
	$: ddPct = num(dashboard?.risk?.drawdown_pct) === null ? null : Number(dashboard?.risk?.drawdown_pct) * 100;
	$: ddLimitPct = num(risk?.limits?.max_drawdown) === null ? null : Number(risk?.limits?.max_drawdown) * 100;
	$: budget = risk?.portfolio_budget_live ?? null;
	$: ({used: riskUsed, limit: riskLimit, percent: budgetUsed} = liveBudget(risk));
	$: books = budget?.per_book ?? {};
	$: sharedPoolOn = budget?.allocator === 'pool';
	$: riskBudgetPct = num(budget?.shared_pool?.active ? budget.shared_pool.max_total_risk_pct : budget?.limits_pct?.live_max_total_open_risk_pct);

	$: bookCount = sessions.length;
	$: bookIssue = windowIssue(realized?.all) || (incompleteBooks || sessions.some((session) => num(session.capital) === null) ? 'Book history incomplete' : '');
	$: bookTotal = sessions.reduce((sum, session) => sum + (num(session.capital) ?? 0), 0);
	$: bookStart = sessions.reduce((sum, session) => sum + (num(session.initial_capital) ?? 10_000), 0);
	$: bookChange = bookTotal - bookStart;
	$: sortedBooks = [...sessions].sort((a, b) => (num(a.capital) ?? 0) - (num(b.capital) ?? 0));

	function windowIssue(win?: LiveRealizedWindow): string {
		return coverageNote(win) || (win && win.closed > 0 && measuredNet(win) === null ? 'Net unavailable' : '');
	}

	function meterTone(fraction: number): string {
		return fraction >= 0.8 ? 'bg-[#e5574f]' : fraction >= 0.5 ? 'bg-[#e7b24a]' : 'bg-sc-ink2';
	}
</script>

{#snippet realizedBlock()}
	<div class="grid min-w-0 gap-1 text-[12px]">
		{#each ['7d', '30d', 'all'] as key}
			{@const win = realized?.[key as '7d' | '30d' | 'all']}
			{@const net = measuredNet(win)}
			{@const issue = windowIssue(win)}
			<div class="flex min-w-0 flex-wrap items-baseline gap-x-2">
				<span class="w-10 text-[11px] text-sc-ink3">{key === 'all' ? 'All time' : key}</span>
				{#if issue}
					<span class="min-w-0 text-[11px] text-amber-300">{issue}</span>
				{:else}
					<span class={`font-plex-mono text-[13px] font-medium ${toneClass(net)}`}>{fmtUsd(net, { signed: true, digits: net !== null && Math.abs(net) >= 1000 ? 0 : 2 })}</span>
					<span class="text-[11px] text-sc-ink3">{win?.closed ?? '—'} trade{win?.closed === 1 ? '' : 's'}</span>
				{/if}
			</div>
		{/each}
	</div>
{/snippet}

{#if compact}
	<section class="summary rounded-xl border border-sc-line bg-sc-panel text-sc-ink" aria-label={mode === 'live' ? 'Account' : 'Paper books'} data-testid="desk-account">
		<button type="button" class="equity" on:click={() => dispatch('inspect','portfolio')}>
			<div>
				<span>{mode === 'paper' ? 'Paper books' : account?.source === 'paper' ? 'Simulated equity' : 'Account equity'} <DeskIcon name="right" size={13}/></span>
				<strong>{mode === 'live' ? fmtUsd(equity) : bookIssue ? '—' : fmtUsd(bookTotal)}</strong>
				{#if mode === 'live'}
					<small class={toneClass(today)}>{fmtUsd(today,{signed:true})} · {fmtPct(todayPct)} today</small>
				{:else if bookIssue}<small class="text-amber-300">{bookIssue}</small>
				{:else}<small class={toneClass(bookChange)}>{fmtUsd(bookChange,{signed:true})} · {bookCount} books</small>{/if}
			</div>
			{#if history.length > 1 && (mode === 'live' || !bookIssue)}
				<div class="trend" title="Realized P&L of current strategies">
					<DeskSparkline points={history.map(p => p.value)} width={130} height={48} label="Realized P&L of current strategies" color="var(--desk-accent)" />
				</div>
			{/if}
		</button>
		<button type="button" on:click={() => dispatch('inspect','positions')}>
			<span>{readOnly ? 'Strategy P&L · open' : 'Open P&L'} <DeskIcon name="right" size={13}/></span>
			<strong class={toneClass(openPnl)}>{fmtUsd(openPnl, {signed:true})}</strong>
			<small>{pendingEntries ? `${pendingEntries} awaiting confirmation` : `${openLegs} position${openLegs === 1 ? '' : 's'}`}</small>
		</button>
		<button type="button" on:click={() => dispatch('inspect','risk')}>
			<span>Risk to stops <DeskIcon name="right" size={13}/></span>
			<strong>{fmtUsd(riskAtStops)}</strong>
			{#if mode === 'live' && !readOnly && budgetUsed !== null}
				<div class="budget"><small>Budget {budgetUsed.toFixed(0)}%</small>
				<div class="meter" title={`${budget?.shared_pool?.active ? 'Normal' : 'Stop'} risk budget · ${fmtUsd(riskUsed)} of ${fmtUsd(riskLimit)}`}>
					<i class={budgetUsed >= 100 ? 'bg-red-400' : 'bg-sc-accent'} style:width={`${Math.min(100,budgetUsed)}%`}></i>
				</div></div>
			{:else}
				<small>{stops !== null ? `${stops} of ${openLegs} stops recorded` : 'Check positions'}</small>
			{/if}
		</button>
		<button type="button" class="health" on:click={() => dispatch('inspect','execution')}>
			<span>Execution <DeskIcon name="right" size={13}/></span>
			<strong class:good={mode === 'paper' || equity !== null && !readOnly}>
				<DeskIcon name="shield" size={17}/>
				{mode === 'paper' ? 'Simulated' : readOnly ? 'Read only' : equity === null ? 'Check wallet' : 'Balance synced'}
			</strong>
			{#if readOnly || mode === 'paper'}
				<small>{windowIssue(realized?.all) || `${fmtUsd(measuredNet(realized?.all), {signed:true})} realized`}</small>
			{:else}<small>{account?.synced_at && equity !== null ? 'Wallet · '+ago(account.synced_at, now) : 'Sync unavailable'}</small>{/if}
		</button>
	</section>
{:else}
<section class="grid grid-cols-2 overflow-hidden rounded-md border border-sc-line bg-sc-panel md:grid-cols-4 2xl:grid-cols-7 [&>*:last-child]:border-r-0" aria-label={mode === 'live' ? 'Account' : 'Paper books'} data-testid="desk-account">
	{#if mode === 'live'}
		<div class={tile}>
			<span class={label}>{account?.source === 'paper' ? 'Simulated equity' : equity === null ? 'Equity unavailable' : 'Equity'}</span>
			<span class={big}>{fmtUsd(equity)}</span>
			{#if readOnly || sharedPoolOn}<span class="text-[12px] text-sc-ink3">Main wallet · Shared capital{sharedPoolOn ? ' pool' : ''}</span>{:else}<span class="text-[12px] text-sc-ink3">Long wallet <b class="font-medium text-sc-ink2">{fmtUsd(books.long?.equity_usd)}</b> · short <b class="font-medium text-sc-ink2">{fmtUsd(books.short?.equity_usd)}</b></span>{/if}
			<span class="text-[12px] text-sc-ink3">{account?.synced_at ? `Synced ${ago(account.synced_at, now)}` : 'Balance not synced yet'}</span>
		</div>
		<div class={tile}>
			<span class={label}>Today</span>
			<span class={`${big} ${toneClass(today)}`}>{fmtUsd(today, { signed: true })}<small class="ml-1 text-[12px] font-normal text-sc-ink3">{fmtPct(todayPct)}</small></span>
			<span class="text-[12px] text-sc-ink3">Daily loss limit {fmtPct(dayLimitPct, 0, false)} · used <b class="font-medium text-sc-ink2">{fmtPct(todayPct === null ? null : lossUsed, 2, false)}</b></span>
			{#if dayLimitPct && todayPct !== null}
				<span class="relative mt-1 h-[5px] overflow-hidden rounded bg-sc-line2"><i class={`absolute inset-y-0 left-0 min-w-[2px] rounded ${meterTone(lossUsed / dayLimitPct)}`} style={`width:${Math.min(100, (lossUsed / dayLimitPct) * 100)}%`}></i></span>
			{/if}
		</div>
		<div class={tile}>
			<span class={label}>{readOnly ? 'Strategy P&L · open' : 'Open P&L'}</span>
			<span class={`${big} ${toneClass(openPnl)}`}>{fmtUsd(openPnl, { signed: true })}</span>
			<span class="text-[12px] text-sc-ink3">{pendingEntries ? `${pendingEntries} awaiting entry confirmation · ${openLegs} confirmed` : openLegs ? `${openLegs} open position${openLegs === 1 ? '' : 's'} · ${openLong} long, ${openShort} short` : readOnly ? 'No open strategy positions' : 'No open live positions'}</span>
		</div>
		<div class={tile}>
			<span class={label}>Realized, net of costs</span>
			{@render realizedBlock()}
		</div>
		<div class={tile}>
			<span class={label}>Drawdown</span>
			<span class={big}>{fmtPct(ddPct, 1, false)}</span>
			<span class="text-[12px] text-sc-ink3">From peak <b class="font-medium text-sc-ink2">{fmtUsd(dashboard?.risk?.high_water_mark)}</b> · limit {fmtPct(ddLimitPct, 0, false)}</span>
			{#if ddLimitPct && ddPct !== null}
				<span class="relative mt-1 h-[5px] overflow-hidden rounded bg-sc-line2"><i class={`absolute inset-y-0 left-0 min-w-[2px] rounded ${meterTone(ddPct / ddLimitPct)}`} style={`width:${Math.min(100, (ddPct / ddLimitPct) * 100)}%`}></i></span>
			{/if}
		</div>
		<div class={tile}>
			<span class={label}>{budget?.shared_pool?.active ? 'Stressed loss' : readOnly ? 'Strategy risk in use' : 'Risk in use'}</span>
			<span class={big}>{riskUsed == null ? 'Unknown' : fmtUsd(riskUsed)}<small class="ml-1 text-[12px] font-normal text-sc-ink3">of {fmtUsd(riskLimit)}</small></span>
			<span class="text-[12px] text-sc-ink3">{budget?.shared_pool?.active ? 'Gap, slippage and costs' : 'Loss if every stop hits'} · budget {fmtPct(riskBudgetPct, riskBudgetPct !== null && !Number.isInteger(riskBudgetPct) ? 1 : 0, false)} of equity</span>
			{#if riskUsed !== null}<span class="relative mt-1 h-[5px] overflow-hidden rounded bg-sc-line2"><i class={`absolute inset-y-0 left-0 rounded ${meterTone(riskLimit && riskUsed !== null ? riskUsed / riskLimit : 0)}`} style={`width:${riskLimit && riskUsed !== null ? Math.min(100, (riskUsed / riskLimit) * 100) : 0}%`}></i></span>{/if}
		</div>
		<div class={tile}>
			<span class={label}>Margin</span>
			<span class={big}>{fmtUsd(account?.totalMarginUsed)}<small class="ml-1 text-[12px] font-normal text-sc-ink3">used</small></span>
			<span class="text-[12px] text-sc-ink3">Withdrawable <b class="font-medium text-sc-ink2">{fmtUsd(account?.withdrawable)}</b></span>
			<span class="text-[12px] text-sc-ink3">Wallet cap {fmtPct(num(budget?.limits_pct?.live_max_book_margin_pct), 0, false)}{readOnly ? '' : ' of each wallet'}</span>
		</div>
	{:else}
		<div class={tile}>
			<span class={label}>Paper books</span>
			{#if bookIssue}
				<span class="text-[12px] text-amber-300">{bookIssue}</span>
				<span class="text-[12px] text-sc-ink3">{bookCount} books started at {fmtUsd(bookStart, { digits: 0 })}</span>
			{:else}
				<span class={big}>{fmtUsd(bookTotal, { digits: 0 })}</span>
				<span class="text-[12px] text-sc-ink3">{bookCount} books started at {fmtUsd(bookStart, { digits: 0 })} · <b class={`font-medium ${toneClass(bookChange)}`}>{fmtUsd(bookChange, { signed: true, digits: 0 })}</b></span>
			{/if}
		</div>
		<div class={tile}>
			<span class={label}>{readOnly ? 'Strategy P&L · open' : 'Open P&L'}</span>
			<span class={`${big} ${toneClass(openPnl)}`}>{fmtUsd(openPnl, { signed: true })}</span>
			<span class="text-[12px] text-sc-ink3">{openLegs ? `${openLegs} open position${openLegs === 1 ? '' : 's'}` : 'No open paper positions'}</span>
		</div>
		<div class={tile}>
			<span class={label}>Realized, net of costs</span>
			{@render realizedBlock()}
			<!-- The paper totals cover the strategies in paper now, so they differ
			     from a sum over every paper trade once strategies have left. -->
			<span class="text-[11px] text-sc-ink3" data-testid="desk-paper-realized-scope">Strategies in paper now. Trades of strategies that left paper are not counted.</span>
		</div>
		<div class={tile}>
			<span class={label}>Positions</span>
			<span class={big}>{openLegs}</span>
			<span class="text-[12px] text-sc-ink3">{openLong} long · {openShort} short</span>
		</div>
		<div class={tile}>
			<span class={label}>Win rate, 30 days</span>
			{#if monthIssue}
				<span class="text-[12px] text-amber-300">{monthIssue}</span>
			{:else}
				<span class={big}>{month?.win_rate != null ? fmtPct(month.win_rate * 100, 0, false) : '—'}</span>
				<span class="text-[12px] text-sc-ink3">{month?.wins ?? '—'} wins · {month?.losses ?? '—'} losses · profit factor {month?.profit_factor?.toFixed(2) ?? '—'}</span>
				<span class="text-[11px] text-sc-ink3">Win rate excludes breakeven trades.</span>
			{/if}
		</div>
		<div class={tile}>
			<span class={label}>Risk at stops</span>
			<span class={big}>{fmtUsd(riskAtStops, { digits: 0 })}</span>
			<span class="text-[12px] text-sc-ink3">{openLegs ? `From marks to stops · largest ${maxBookRiskPct !== null ? fmtPct(maxBookRiskPct, 1, false) : '—'} of one book` : 'No open paper positions'}</span>
		</div>
		<div class={tile}>
			<span class={label}>Books</span>
			{#if bookIssue}
				<span class="text-[12px] text-sc-ink3">Rankings require complete book history.</span>
			{:else}
			<span class="text-[12px] text-sc-ink3">Best <b class={`font-plex-mono font-medium ${toneClass((num(sortedBooks[sortedBooks.length - 1]?.capital) ?? 0) - (num(sortedBooks[sortedBooks.length - 1]?.initial_capital) ?? 10_000))}`}>{sortedBooks.length ? `${sortedBooks[sortedBooks.length - 1].strategy_id ?? sortedBooks[sortedBooks.length - 1].strategy_name} ${fmtUsd(sortedBooks[sortedBooks.length - 1].capital, { digits: 0 })}` : '—'}</b></span>
			<span class="text-[12px] text-sc-ink3">Worst <b class={`font-plex-mono font-medium ${toneClass((num(sortedBooks[0]?.capital) ?? 0) - (num(sortedBooks[0]?.initial_capital) ?? 10_000))}`}>{sortedBooks.length ? `${sortedBooks[0].strategy_id ?? sortedBooks[0].strategy_name} ${fmtUsd(sortedBooks[0].capital, { digits: 0 })}` : '—'}</b></span>
			{/if}
		</div>
	{/if}
</section>

{/if}

<style>
	.summary {
		display:grid;grid-template-columns:1.6fr 1fr 1.15fr 1fr;gap:1px;overflow:hidden;
		background:var(--line);
	}
	.summary button {
		display:flex;flex-direction:column;gap:4px;justify-content:center;align-items:flex-start;
		padding:16px var(--pad);text-align:left;min-width:0;overflow-wrap:anywhere;
		background:#101824;
	}
	.summary button:is(:hover,:focus-visible){background-color:#162234;outline-offset:-3px}
	.summary button:hover span{color:var(--desk-accent)}
	.summary .equity{background-image:linear-gradient(120deg,#1e426c55,transparent);flex-direction:row;align-items:center;justify-content:space-between;gap:12px}
	.summary strong,.summary span{display:flex;align-items:center;gap:4px}
	.summary strong{font-size:clamp(18px,1.65vw,24px);font-weight:620;line-height:1.4;letter-spacing:-.6px}
	.summary .equity strong{font-size:clamp(22px,2.1vw,30px)}
	.summary span {font-size:13px}
	.summary small{font-size:12px}
	.summary span,.summary small:not([class]){color:var(--muted)}
	.health strong{font-size:17px;gap:6px}
	.good{color:var(--gain)}
	.trend {min-width:54px;flex-shrink:1}
	.trend :global(svg){max-width:100%}
	.budget {display:flex;align-items:center;gap:8px;width:100%;white-space:nowrap}
	.meter {flex:1;height:6px;background:var(--line);mask:repeating-linear-gradient(to right,black 0 calc(5% - 2px),transparent calc(5% - 2px) 5%)}
	.meter i{display:block;height:100%}
	@container (max-width:1000px){.summary button{padding-inline:12px}.summary strong{font-size:18px}.health strong{font-size:15px}.trend{display:none}}
	@container (max-width:750px){
		.summary{grid-template-columns:repeat(2,minmax(0,1fr))}
		.summary .equity strong{font-size:20px}
		.summary button{padding:12px;justify-content:flex-start}
		.summary .health strong {flex-wrap:wrap}
		.budget {flex-wrap:wrap}
		.meter {min-width:44px}
	}
	@container (max-width:390px) {
		.summary span {font-size:12px}
		.summary strong,.summary .equity strong {font-size:16px}
		.summary button{padding:10px}
		.summary .health strong{font-size:14px}
		.summary .health strong :global(svg){display:none}
	}
</style>
