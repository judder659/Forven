<script lang="ts">
	import { accountPolicy } from '$lib/utils/tradingDesk/gates';
	/**
	 * One line that says whether real money is trading and whether it is safe.
	 * LIVE comes from live-stage strategies and live-armed bots — the global
	 * mode distinguishes a quiet live desk from a paper-only session.
	 */
	import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet } from '$lib/api/dashboard';
	import { formatAge, killSwitchDisarmed, liveNetwork, parseTime, type liveActivity } from '$lib/utils/liveDashboard';

	export let dashboard: ForvenDashboardResponse | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let fleet: LiveFleet | null = null;
	export let now = Date.now();
	export let activity: ReturnType<typeof liveActivity>;
	export let loading: boolean;

	$: ({ strategyCount, botCount, positionCount, live } = activity);
	$: network = liveNetwork(dashboard);
	$: armedLabel = [
		strategyCount > 0 ? `${strategyCount} ${strategyCount === 1 ? 'strategy' : 'strategies'}` : '',
		botCount > 0 ? `${botCount} ${botCount === 1 ? 'bot' : 'bots'}` : '',
		positionCount > 0 ? `${positionCount} open ${positionCount === 1 ? 'position' : 'positions'}` : '',
	].filter(Boolean).join(' + ');
	$: tradingAllowed = accountPolicy(dashboard, risk);
	$: killActive = Boolean(risk?.kill_switch_active);
	$: killDisarmed = killSwitchDisarmed(risk);
	$: openBreakers = Object.entries(dashboard?.circuit_breakers ?? {}).filter(
		([, state]) => state && String(state).toLowerCase() !== 'closed',
	);
	$: recovery = dashboard?.recovery ?? null;
	$: staleAfterMs = (fleet?.stale_after_seconds ?? 1800) * 1000;
	$: lastScanTs = parseTime(dashboard?.last_scan ?? null);
	$: scanStale = lastScanTs === null || now - lastScanTs > staleAfterMs;

	let expanded = false;
	const chip = 'rounded px-2 py-0.5 break-words';
	const calm = 'text-sc-ink2';
	const good = 'text-emerald-400';
	const warn = 'border border-amber-800 bg-amber-500/5 text-amber-300';
	const bad = 'border border-red-800 bg-red-500/10 text-red-300';
</script>

<div
	class="flex flex-wrap items-center gap-x-2 gap-y-1.5 text-[13px] font-medium"
	data-testid="live-status-bar"
>
	{#if live}
		<span
			class="{chip} flex items-center gap-2 {network === 'mainnet' ? bad : network === 'testnet' ? good : warn}"
			title={network === 'mainnet' ? 'Mainnet orders use real funds' : network === 'testnet' ? 'Testnet orders are simulated' : 'Check the exchange network'}
			data-testid="live-mode"
		>
			Live · {network === 'testnet' ? 'testnet (simulated)' : network ?? 'network unknown'} · {armedLabel}
		</span>
	{:else if loading}
		<span class="{chip} {calm}">Loading live status…</span>
	{:else if activity.liveIdle}
		<span class="{chip} {network === 'testnet' ? good : bad}" data-testid="live-mode">
			Live mode · {network ?? 'network unknown'} · no open positions
		</span>
	{:else if activity.paperOnly}
		<span class="{chip} {calm} font-bold" data-testid="live-mode">Paper only · no live strategies</span>
	{:else}
		<span class="{chip} {warn}" data-testid="live-mode">Live status unknown</span>
	{/if}
	{#if activity.mismatch}
		<a class="{chip} {warn} underline" href="/live-trades">Counts disagree. Check live trades →</a>
	{/if}

	{#if dashboard}
		<button class="text-sc-accent hover:underline" aria-expanded={expanded} on:click={() => expanded = !expanded}>
			{expanded ? 'Hide checks −' : 'System checks +'}
		</button>
		{#if expanded || tradingAllowed !== true}
		<a href="/risk" class="{chip} {tradingAllowed === null ? warn : tradingAllowed ? good : bad}" title={dashboard.trading_reason ?? ''}>
			{tradingAllowed === null ? 'Trading status unknown' : tradingAllowed ? (dashboard.account?.source === 'paper' ? 'Simulated account' : 'Allowed by policy') : `Trading halted: ${dashboard.trading_reason ?? 'unknown'}`}
		</a>
		{/if}
	{/if}

	{#if killActive}
		<a href="/risk" class="{chip} {bad} font-bold">Kill switch tripped</a>
	{:else if killDisarmed}
		<a href="/risk" class="{chip} {warn}" title="Auto-trigger is off: reaching the max-drawdown limit will not halt trading or close positions.">
			Kill switch disarmed
		</a>
	{:else if expanded && risk?.kill_switch_enabled === true && risk.kill_switch_active === false}
		<span class="{chip} {calm}">Kill switch armed</span>
	{/if}

	{#if risk?.daily_loss_halt}
		<a href="/risk" class="{chip} {bad}">Daily-loss halt</a>
	{/if}

	{#if dashboard}
		{#if openBreakers.length > 0}
			<span class="{chip} {warn}" title="Hyperliquid circuit breakers">
				Breaker open: {openBreakers.map(([name]) => name.replace(/^hl_/, '')).join(', ')}
			</span>
		{:else if expanded && live && dashboard.circuit_breakers?.hl_price === 'closed' && dashboard.circuit_breakers.hl_account === 'closed' && dashboard.circuit_breakers.hl_trade === 'closed'}
			<span class="{chip} {calm}" title="Hyperliquid price, trade and account circuit breakers">Exchange ok</span>
		{/if}

		{#if recovery?.requires_operator}
			<a href="/live-trades" class="{chip} {bad}">Recovery needs you</a>
		{:else if recovery?.active}
			<span class="{chip} {warn}">Recovery running</span>
		{:else if expanded && live && recovery?.last_checked_at}
			<span class="{chip} {calm}" title={recovery.summary ?? ''}>
				Reconciled {formatAge(recovery.last_checked_at, now)} ago
			</span>
		{/if}

		{#if expanded || (live && scanStale)}
		<span
			class="{chip} {scanStale ? warn : calm}"
			title="Last scanner pass over the live strategies"
		>
			{lastScanTs === null ? 'No scan yet' : `Scan ${formatAge(dashboard.last_scan, now)} ago`}
		</span>
		{/if}
	{/if}
</div>
