<script lang="ts">
	import { liveBudget } from '$lib/utils/tradingDesk/portfolio';
	/**
	 * The live account at a glance: real equity, today's move against the daily
	 * loss limit, drawdown against the max-drawdown limit, open risk to stops, and
	 * realized P&L net of fees and funding.
	 */
	import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet, WalletWindow } from '$lib/api/dashboard';
	import { exchangeEquity, WALLET_MAX_AGE_MS } from '$lib/utils/tradingDesk/gates';
	import { finite, formatAge, formatPct, formatUsd, meterTone, pnlTone, realizedSummary, type PnlRange } from '$lib/utils/liveDashboard';

	export let dashboard: ForvenDashboardResponse | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let fleet: LiveFleet | null = null;
	export let pnlRange: PnlRange = '30d';
	export let wallet: WalletWindow | null = null;

	$: account = dashboard?.account ?? {};
	export let now = Date.now();
	$: equity = exchangeEquity(dashboard, now);
	$: realBalance = equity !== null;
	$: walletAge = account.synced_at ? formatAge(account.synced_at, now) : '';
	$: stale = !!account.synced_at && now - Date.parse(account.synced_at) > WALLET_MAX_AGE_MS;
	$: budget = risk?.portfolio_budget_live ?? null;
	$: books = Object.entries(budget?.per_book ?? {})
		.map(([label, book]) => ({ label, equity: finite(book.equity_usd) }))
		.filter((book) => book.equity !== null);

	$: day = dashboard?.daily_risk;
	$: dayStart = day?.date && day.date !== new Date(now).toISOString().slice(0, 10) ? null : finite(day?.start_equity);
	$: dayPnl = equity !== null && dayStart !== null && dayStart > 0 ? equity - dayStart : null;
	$: dayPct = dayPnl !== null && dayStart ? dayPnl / dayStart : null;
	$: dailyLimit = finite(risk?.limits?.daily_loss_limit);
	$: dayLossUsed = dayPct !== null && dailyLimit ? Math.max(0, -dayPct) / dailyLimit : null;

	$: hwm = finite(risk?.high_water_mark) ?? finite(dashboard?.risk?.high_water_mark);
	$: drawdown = finite(dashboard?.risk?.drawdown_pct)
		?? (hwm && equity !== null ? Math.max(0, (hwm - equity) / hwm) : null);
	$: maxDrawdown = finite(risk?.limits?.max_drawdown);
	$: drawdownUsed = drawdown !== null && maxDrawdown ? drawdown / maxDrawdown : null;

	$: budgetView = liveBudget(risk);
	$: riskUsed = budgetView.percent === null ? null : budgetView.percent / 100;
	$: riskLabel = budgetView.shared ? 'Normal risk' : 'Entry risk to stops';

	let expanded = false;
	$: realized = fleet?.realized?.[pnlRange];
	$: result = realizedSummary(realized);

	function width(fraction: number | null): string {
		if (fraction === null) return '0%';
		return `${Math.min(100, Math.max(0, fraction * 100)).toFixed(1)}%`;
	}
</script>

<section class="overflow-hidden rounded-xl border border-sc-line bg-sc-panel" data-testid="account-tiles">
	<div class="grid items-center gap-5 p-4 sm:p-6 lg:grid-cols-[minmax(220px,0.38fr)_minmax(0,1fr)]">
		<div class="flex flex-col items-start">
			<h2 class="text-sm text-sc-ink2">Exchange equity</h2>
			<div class="mt-1 break-all text-3xl font-semibold tracking-tight text-sc-ink tabular-nums xl:text-4xl">{realBalance ? formatUsd(equity) : 'Unavailable'}</div>
			{#if realBalance}
				<span class="mt-1 text-xs text-sc-ink3">Wallet synced {walletAge} ago</span>
			{:else}
				<p class="mt-2 text-sm text-amber-300" role="status">
					{stale ? 'Wallet data is stale. Last sync ' + walletAge + ' ago.' : 'Wallet balance could not be verified.'}
					<a href="/live-trades" class="underline">Check live trades</a>
				</p>
			{/if}
			<div class="mt-2 flex flex-wrap gap-2 text-sm">
				<span class="font-medium {pnlTone(dayPnl)}">
					{formatUsd(dayPnl, true)}
					{#if dayPct !== null} ({dayPct >= 0 ? '+' : '−'}{formatPct(Math.abs(dayPct), 2)}){/if}
				</span>
				<span class="text-sc-ink3">today (UTC)</span>
			</div>
			<div class="mt-4 flex flex-wrap gap-x-4 gap-y-1 text-sm text-sc-ink2 lg:mt-6 lg:flex-col">
				<span class:text-amber-300={(drawdownUsed ?? 0) >= 0.8}>Drawdown {formatPct(drawdown, 1)}</span>
				<span class:text-amber-300={(riskUsed ?? 0) >= 0.8}>{riskLabel} {formatUsd(budgetView.used)}</span>
				{#if (dayLossUsed ?? 0) >= 0.8}<span class="text-amber-300">Daily loss limit used {formatPct(dayLossUsed, 0)}</span>{/if}
			</div>
			<button type="button" class="mt-4 text-sm font-medium text-sc-accent hover:underline" aria-expanded={expanded}
				aria-controls="account-details" on:click={() => expanded = !expanded}>{expanded ? 'Hide details −' : 'Account details +'}</button>
		</div>
		<slot />
	</div>
	<div id="account-details" hidden={!expanded} class="border-t border-sc-line p-4">
	<div class="grid grid-cols-2 gap-3 lg:grid-cols-5">
	<div class="min-w-0 p-2">
		<div class="text-[13px] font-medium text-sc-ink2">Exchange equity</div>
		<div class="mt-1 font-mono break-words text-lg font-semibold text-sc-ink">
			{realBalance ? formatUsd(equity) : 'Unavailable'}
		</div>
		<div class="mt-1 text-xs text-sc-ink3">
			{#if realBalance && books.length > 0}
				{books.map((book) => `${book.label} ${formatUsd(book.equity)}`).join(' · ')}
			{:else if realBalance}
				free {formatUsd(finite(account.withdrawable))} · margin {formatUsd(finite(account.totalMarginUsed))}
			{:else}
				Waiting for a verified balance
			{/if}
		</div>
	</div>

	<div class="min-w-0 p-2">
		<div class="text-[13px] font-medium text-sc-ink2">Today (UTC)</div>
		<div class="mt-1 font-mono break-words text-lg font-semibold {pnlTone(dayPnl)}">
			{formatUsd(dayPnl, true)}
			<span class="text-xs font-normal">{dayPct !== null ? `(${dayPct >= 0 ? '+' : '−'}${formatPct(Math.abs(dayPct), 2)})` : ''}</span>
		</div>
		<div class="mt-1 h-1 bg-sc-raise" title="Share of the daily loss limit used">
			<div class="h-1 {meterTone(dayLossUsed)}" style="width: {width(dayLossUsed)}"></div>
		</div>
		<div class="mt-1 text-xs text-sc-ink3">
			{dailyLimit ? `daily loss limit ${formatPct(dailyLimit, 0)}` : 'daily loss limit —'}
		</div>
	</div>

	<div class="min-w-0 p-2">
		<div class="text-[13px] font-medium text-sc-ink2">Drawdown</div>
		<div class="mt-1 font-mono break-words text-lg font-semibold text-sc-ink">{formatPct(drawdown, 1)}</div>
		<div class="mt-1 h-1 bg-sc-raise" title="Share of the max-drawdown limit used">
			<div class="h-1 {meterTone(drawdownUsed)}" style="width: {width(drawdownUsed)}"></div>
		</div>
		<div class="mt-1 text-xs text-sc-ink3">
			peak {formatUsd(hwm)} · limit {formatPct(maxDrawdown, 0)}
		</div>
	</div>

	<div class="min-w-0 p-2">
		<div class="text-[13px] font-medium text-sc-ink2">{riskLabel}</div>
		<div class="mt-1 font-mono break-words text-lg font-semibold text-sc-ink">{formatUsd(budgetView.used)}</div>
		<div class="mt-1 h-1 bg-sc-raise" title="Share of the portfolio risk budget used">
			<div class="h-1 {meterTone(riskUsed)}" style="width: {width(riskUsed)}"></div>
		</div>
		<div class="mt-1 text-xs text-sc-ink3">{formatPct(riskUsed, 1)} of {formatUsd(budgetView.limit)} budget</div>
	</div>

	<div class="min-w-0 col-span-2 p-2 lg:col-span-1" data-testid="realized-tile">
		{#if wallet}
			<div class="text-[13px] font-medium text-sc-ink2">Wallet net · {pnlRange} UTC</div>
			<div class="mt-1 font-mono break-words text-lg font-semibold {pnlTone(wallet.net)}">{formatUsd(wallet.net, true)}</div>
			<div class="mt-1 text-xs text-sc-ink3">{wallet.fills} fills · {formatUsd(wallet.gross, true)} gross</div>
			<div class="text-xs text-sc-ink3">Fees {formatUsd(-wallet.fees, true)} · Funding {formatUsd(wallet.funding, true)}</div>
		{:else}
			<div class="text-[13px] font-medium text-sc-ink2" title="Closed live trades, net of recorded fees and funding">
				{result.partial ? 'Measured net only' : 'Realized net'} · {pnlRange === 'all' ? 'All time' : pnlRange}
			</div>
			<div class="mt-1 font-mono break-words text-lg font-semibold {pnlTone(result.amount)}">
				{formatUsd(result.amount, true)}
			</div>
			{#if realized}
				<div class="mt-1 text-xs {result.partial ? 'text-amber-300' : 'text-sc-ink3'}">{result.coverage}</div>
				{#if result.amount !== null}
					<div class="text-xs text-sc-ink3">
						{result.partial ? 'Measured only · ' : ''}win {formatPct(realized.win_rate, 0)} · PF {realized.profit_factor?.toFixed(2) ?? '—'}
					</div>
				{/if}
			{/if}
		{/if}
	</div>
</div>
	</div>
</section>
