<script lang="ts">
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { liveBudget } from '$lib/utils/tradingDesk/portfolio';
	/**
	 * The live account at a glance: real equity, today's move against the daily
	 * loss limit, drawdown against the max-drawdown limit, open risk to stops, and
	 * realized P&L net of fees and funding.
	 */
	import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet, WalletWindow } from '$lib/api/dashboard';
	import { exchangeEquity, WALLET_MAX_AGE_MS } from '$lib/utils/tradingDesk/gates';
	import { finite, formatAge, formatPct, formatUsd, meterTone, realizedSummary, type PnlRange } from '$lib/utils/liveDashboard';

	export let dashboard: ForvenDashboardResponse | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let fleet: LiveFleet | null = null;
	export let pnlRange: PnlRange = '30d';
	export let wallet: WalletWindow | null = null;
	export let now = Date.now();

	$: account = dashboard?.account ?? {};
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

	$: meters = [
		{ label: 'Daily loss limit used', amount: formatPct(dayLossUsed, 0), limit: null, fraction: dayLossUsed },
		{ label: 'Drawdown', amount: formatPct(drawdown, 1), limit: formatPct(maxDrawdown, 0), fraction: drawdownUsed },
		{ label: riskLabel, amount: formatUsd(budgetView.used), limit: formatUsd(budgetView.limit), fraction: riskUsed },
	];
</script>

<section class="account" aria-label="Live account" data-testid="account-tiles">
	<div class="layout">
		<div class="card balance">
			<header>
				<h2>Exchange equity</h2>
				{#if realBalance}
					<span class="sync" title={account.synced_at}>Wallet synced {walletAge} ago</span>
				{/if}
			</header>
			<div class="value">{realBalance ? formatUsd(equity) : 'Unavailable'}</div>
			{#if realBalance}
				<div class="today">
					<span class:positive={(dayPnl ?? 0) > 0} class:negative={(dayPnl ?? 0) < 0}>
						{formatUsd(dayPnl, true)}
						{#if dayPct !== null} ({dayPct >= 0 ? '+' : '−'}{formatPct(Math.abs(dayPct), 2)}){/if}
					</span>
					today (UTC)
				</div>
			{:else}
				<p class="warning" role="status">
					{stale ? 'Wallet data is stale. Last sync ' + walletAge + ' ago.' : 'Wallet balance could not be verified.'}
					<a href="/live-trades">Check live trades →</a>
				</p>
			{/if}

			<div class="meters">
				{#each meters as meter}
					<div>
						<div class="line" class:warning={(meter.fraction ?? 0) >= 0.8}>
							<span>{meter.label}</span>{' '}
							<strong>{meter.amount}{#if meter.limit}<small> / {meter.limit}</small>{/if}</strong>
						</div>
						<div class="track" class:missing={meter.fraction === null} title={meter.label + ' · ' + formatPct(meter.fraction)}>
							<div class={meterTone(meter.fraction)} style:width={width(meter.fraction)}></div>
						</div>
					</div>
				{/each}
			</div>
			<footer>
				<button type="button" aria-expanded={expanded} aria-controls="account-details" on:click={() => expanded = !expanded}>
					{expanded ? 'Hide details' : 'Account details'} <AgentIcon name="chevron" size={14} />
				</button>
				<a href="/risk">Risk →</a>
			</footer>
		</div>

		<div class="card performance"><slot /></div>

		<div id="account-details" hidden={!expanded} class="card breakdown">
			<div>
				<h3>Exchange equity</h3>
				<strong>{realBalance ? formatUsd(equity) : 'Unavailable'}</strong>
				{#if realBalance && books.length > 0}
					<p>{books.map((book) => `${book.label} ${formatUsd(book.equity)}`).join(' · ')}</p>
				{:else if realBalance}
					<p>Free {formatUsd(finite(account.withdrawable))} · margin {formatUsd(finite(account.totalMarginUsed))}</p>
				{:else}
					<p>Waiting for a verified balance</p>
				{/if}
			</div>
			<div>
				<h3>Today (UTC)</h3>
				<strong class:positive={(dayPnl ?? 0) > 0} class:negative={(dayPnl ?? 0) < 0}>{formatUsd(dayPnl, true)}</strong>
				<p>Daily loss limit {formatPct(dailyLimit, 0)}</p>
			</div>
			<div>
				<h3>Drawdown</h3>
				<strong>{formatPct(drawdown, 1)}</strong>
				<p>Peak {formatUsd(hwm)} · limit {formatPct(maxDrawdown, 0)}</p>
			</div>
			<div>
				<h3>{riskLabel}</h3>
				<strong>{formatUsd(budgetView.used)}</strong>
				<p>{formatPct(riskUsed, 1)} of {formatUsd(budgetView.limit)} budget</p>
			</div>
			<div data-testid="realized-tile">
				{#if wallet}
					<h3>Wallet net · {pnlRange} UTC</h3>
					<strong class:positive={wallet.net > 0} class:negative={wallet.net < 0}>{formatUsd(wallet.net, true)}</strong>
					<p>{wallet.fills} fills · {formatUsd(wallet.gross, true)} gross</p>
					<p>Fees {formatUsd(-wallet.fees, true)} · Funding {formatUsd(wallet.funding, true)}</p>
				{:else}
					<h3 title="Closed live trades, net of recorded fees and funding">
						{result.partial ? 'Measured net only' : 'Realized net'} · {pnlRange === 'all' ? 'All time' : pnlRange}
					</h3>
					<strong class:positive={(result.amount ?? 0) > 0} class:negative={(result.amount ?? 0) < 0}>{formatUsd(result.amount, true)}</strong>
					{#if realized}
						<p class:warning={result.partial}>{result.coverage}</p>
						{#if result.amount !== null}
							<p>{result.partial ? 'Measured only · ' : ''}win {formatPct(realized.win_rate, 0)} · PF {realized.profit_factor?.toFixed(2) ?? '—'}</p>
						{/if}
					{/if}
				{/if}
			</div>
		</div>
	</div>
</section>

<style>
	.account {
		container: account / inline-size;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	.layout { display: grid; grid-template-columns: minmax(305px,31%) minmax(0,1fr); gap: 16px; }
	.card { min-width: 0; padding: 18px 20px; background: #101824; border: 1px solid #253146; border-radius: 14px; }
	.balance { display: flex; flex-direction: column; background: radial-gradient(ellipse at 0 0, #15283e, transparent 80%), #101824; }
	header, footer, .line, .today, button { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; }
	header, footer, .line { justify-content: space-between; }
	h2 { color: #e9f1fe; font-size: 16px; font-weight: 600; }
	.sync, small { font-size: 12px; color: #a4b5cc; font-weight: 400; }
	.value { margin: 8px 0 2px; font-size: clamp(28px, 3.1cqw, 36px); font-weight: 600; line-height: 1.2; letter-spacing: -.035em; color: #f3f7ff; }
	.today span { font-size: 14px; font-weight: 500; }
	.meters { display: grid; align-content: space-evenly; flex: 1; gap: 11px; margin: 18px 0; }
	strong { font-weight: 500; color: #e9f1fe; }
	.positive { color: #59dabc; }
	.negative { color: #ff99a6; }
	.warning, .warning strong { color: #f5bc71; }
	.track { overflow: hidden; height: 5px; margin-top: 5px; border-radius: 4px; background: #243349; }
	.track.missing { background: repeating-linear-gradient(-45deg,#243349 0 4px,transparent 4px 7px); }
	.track div { height: 100%; border-radius: inherit; }
	footer { padding-top: 12px; border-top: 1px solid #253146; }
	a, button { color: #8dbfff; }
	a:hover, button:hover { color: #c8e2ff; }
	button { gap: 5px; }
	button :global(svg) { transform: rotate(90deg); }
	button[aria-expanded=true] :global(svg) { transform: rotate(-90deg); }
	.breakdown:not([hidden]) { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)) minmax(0,1.35fr); grid-column: 1/-1; gap: 16px; }
	h3 { font-weight: 500; }
	.breakdown strong { display: block; margin: 4px 0; font-size: 18px; }
	.breakdown p { font-size: 12px; }
	@container account (max-width: 855px) {
		.layout { grid-template-columns: minmax(0,1fr); gap: 12px; }
		.performance { order: 1; }
		.breakdown:not([hidden]) { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.breakdown div:last-child { grid-column: 1/-1; }
	}
	@container account (min-width: 560px) and (max-width: 855px) {
		.meters { grid-template-columns: repeat(3,minmax(0,1fr)); gap: 20px; }
		.line { display: grid; }
	}
	@container account (max-width: 540px) {
		.card { padding: 14px; }
		.sync { font-size: 11px; }
	}
</style>
