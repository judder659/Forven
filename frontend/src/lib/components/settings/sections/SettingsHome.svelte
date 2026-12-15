<script lang="ts">
	import { onMount } from 'svelte';
	import SettingsSearch from '$lib/components/settings/shell/SettingsSearch.svelte';
	import { getSettingsAuditLog, getForvenDashboard, type ForvenDashboardResponse, type SettingsAuditEntry } from '$lib/api';
	import { openWizard } from '$lib/stores/setupWizard';

	export let settings: Record<string, unknown> = {};
	export let dashboard: ForvenDashboardResponse | null = null;

	let auditLog: SettingsAuditEntry[] = [];
	let auditState: 'loading' | 'error' | 'ready' = 'loading';
	let statusFailed = false;

	async function loadAudit(): Promise<void> {
		auditState = 'loading';
		try {
			auditLog = await getSettingsAuditLog(5);
			auditState = 'ready';
		} catch {
			auditState = 'error';
		}
	}

	async function loadStatus(): Promise<void> {
		statusFailed = false;
		try {
			dashboard = await getForvenDashboard();
		} catch {
			statusFailed = true;
		}
	}

	onMount(() => {
		void loadAudit();
		if (!dashboard) void loadStatus();
	});

	function jumpTo(area: string, id?: string): void {
		if (typeof window === 'undefined') return;
		window.location.hash = id ? `#${area}/${id}` : `#${area}`;
	}

	function str(v: unknown): string {
		if (v === null || v === undefined) return '—';
		if (typeof v === 'string') return v;
		if (typeof v === 'number' || typeof v === 'boolean') return String(v);
		try {
			return JSON.stringify(v);
		} catch {
			return String(v);
		}
	}

	function fmtWhen(iso: string): string {
		try {
			const d = new Date(iso);
			if (Number.isNaN(d.getTime())) return iso;
			return d.toLocaleString();
		} catch {
			return iso;
		}
	}

	// ---- Daily-control tiles ----
	$: missingStatus = !dashboard && !statusFailed ? 'Loading…' : 'Unknown';
	$: systemStatus = dashboard?.paused === true ? 'Paused'
		: dashboard?.daemon_running === false ? 'Daemon off'
		: dashboard?.daemon_running === true ? 'Running' : missingStatus;
	$: killSwitchActive = dashboard?.risk?.kill_switch_active;
	$: haltStatus = killSwitchActive === true ? 'TRIPPED' : killSwitchActive === false ? 'Not tripped' : 'Unknown';
	$: network = settings.hyperliquid_testnet === true ? 'Testnet' : settings.hyperliquid_testnet === false ? 'Mainnet' : 'Unknown';
	$: mainnetArmed = settings.mainnet_armed === true;
	$: realMoney = network === 'Mainnet' && mainnetArmed;
	$: liveStrategies = dashboard?.live_strategy_count;
	$: liveBots = dashboard?.live_bot_count;
	$: systemMode = dashboard?.system_mode;
	const SYSTEM_MODE_LABELS: Record<string, string> = { manual: 'Manual', semi_auto: 'Semi-auto', auto: 'Auto' };

	// ---- Needs-config rules ----
	type Issue = { key: string; label: string; area: string; id?: string };

	$: needsConfig = ((): Issue[] => {
		const issues: Issue[] = [];

		const exchange = (settings.exchange as string | undefined) ?? '';
		if (exchange === 'hyperliquid' && (settings.trading_mode !== 'paper' || realMoney || (liveStrategies ?? 0) > 0 || (liveBots ?? 0) > 0)) {
			const wallet = settings.hyperliquid_wallet as string | undefined;
			const apiAddr = settings.hyperliquid_api_address as string | undefined;
			const hasKey = settings.hyperliquid_has_key as boolean | undefined;
			if (!wallet && !apiAddr && !hasKey) {
				issues.push({
					key: 'hl-creds',
					label: 'Hyperliquid is selected but no credentials are configured.',
					area: 'hyperliquid',
					id: 'hyperliquid.actual_wallet_address',
				});
			}
		}

		return issues;
	})();
</script>

<div class="space-y-6">
	<div class="flex">
		<button
			type="button"
			on:click={openWizard}
			class="terminal-button text-[12px]"
		>
			Open setup wizard
		</button>
	</div>

	{#if statusFailed}
		<div class="flex flex-wrap items-center gap-2 text-sm text-amber-300" role="alert">
			<p>Runtime status is unavailable. Check the connection before trading.</p>
			<button type="button" class="terminal-button" on:click={loadStatus}>Retry status</button>
		</div>
	{/if}
	<!-- Daily-control tiles -->
	<div class="rounded-md grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-px border border-sc-line bg-sc-raise">
		<button
			type="button"
			aria-label="Open system settings (status: {systemStatus ?? 'unknown'})"
			on:click={() => jumpTo('system')}
			class="bg-sc-panel px-4 py-3 text-left hover:bg-sc-panel2 transition-colors"
		>
			<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">System</div>
			<div class="mt-1 text-lg font-bold text-sc-ink">
				{systemStatus}
			</div>
			<div class="mt-1 text-xs text-sc-ink3">Overall runtime state.</div>
		</button>

		<button
			type="button"
			aria-label="Open real-money status (network: {network})"
			on:click={() => jumpTo('hyperliquid')}
			class="bg-sc-panel px-4 py-3 text-left hover:bg-sc-panel2 transition-colors"
		>
			<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Real money · exchange network</div>
			<div class="mt-1 text-lg font-bold" class:text-red-400={realMoney} class:text-sc-ink={!realMoney} data-testid="home-network">
				{network}{network === 'Testnet' ? ' · simulated' : realMoney ? ' · armed' : ''}
			</div>
			<div class="mt-1 text-xs text-sc-ink3">
				{#if network === 'Unknown'}
					Check the network in Exchange.
				{:else if network === 'Testnet'}
					Hyperliquid Testnet uses simulated funds.
				{:else if realMoney}
					Mainnet can use real funds.
				{:else if settings.mainnet_armed === false}
					Mainnet orders are blocked until armed.
				{:else}
					Arming status unknown. Verify before trading.
				{/if}
				{#if (liveStrategies ?? 0) > 0 || (liveBots ?? 0) > 0}
					Live strategies {liveStrategies ?? 'unknown'} · live bots {liveBots ?? 'unknown'}.
				{/if}
			</div>
		</button>

		<a
			href="/risk"
			aria-label="Open the Risk page — kill switch ({haltStatus})"
			class="block bg-sc-panel px-4 py-3 text-left hover:bg-sc-panel2 transition-colors"
		>
			<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Kill Switch</div>
			<div class="mt-1 text-lg font-bold" class:text-red-400={killSwitchActive === true} class:text-sc-ink2={killSwitchActive !== true}>
				{haltStatus}
			</div>
			<div class="mt-1 text-xs text-sc-ink3">Check auto-trigger settings in Risk.</div>
		</a>

		<button
			type="button"
			aria-label="Open automation settings (system mode: {systemMode ?? 'unknown'})"
			on:click={() => jumpTo('automation')}
			class="bg-sc-panel px-4 py-3 text-left hover:bg-sc-panel2 transition-colors"
		>
			<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">Automation</div>
			<div class="mt-1 text-lg font-bold text-sc-ink">
				{systemMode ? SYSTEM_MODE_LABELS[systemMode] ?? systemMode : missingStatus}
			</div>
			<div class="mt-1 text-xs text-sc-ink3">How much runs on its own.</div>
		</button>
	</div>

	<!-- Search -->
	<div class="terminal-card p-4">
		<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 mb-2">Jump to a setting</div>
		<SettingsSearch />
	</div>

	<!-- Needs configuration -->
	<div class="terminal-card">
		<div class="flex items-baseline justify-between border-b border-sc-line px-4 py-2">
			<h3 class="text-[13px] font-semibold text-sc-ink2">Needs configuration</h3>
			<span class="text-xs text-sc-ink3">{needsConfig.length} issue{needsConfig.length === 1 ? '' : 's'}</span>
		</div>
		<div class="p-4">
			{#if needsConfig.length === 0}
				<p class="text-xs text-sc-ink3">
					{#if settings.trading_mode === 'paper'}
						Paper trading works without a Hyperliquid wallet. Connect one in Exchange when ready.
					{:else}
						No setup issues detected. Check Risk before trading.
					{/if}
				</p>
			{:else}
				<ul class="space-y-2">
					{#each needsConfig as issue (issue.key)}
						<li>
							<button
								type="button"
								on:click={() => jumpTo(issue.area, issue.id)}
								class="rounded-md w-full text-left px-3 py-2 border border-yellow-900 bg-yellow-500/5 hover:border-yellow-700 text-[12px] text-yellow-400 transition-colors"
							>
								{issue.label}
							</button>
						</li>
					{/each}
				</ul>
			{/if}
		</div>
	</div>

	<!-- Recently changed -->
	<div class="terminal-card">
		<div class="flex items-baseline justify-between border-b border-sc-line px-4 py-2">
			<h3 class="text-[13px] font-semibold text-sc-ink2">Recently changed</h3>
			{#if auditState === 'ready'}<span class="text-xs text-sc-ink3">last {auditLog.length} change{auditLog.length === 1 ? '' : 's'}</span>{/if}
		</div>
		<div class="p-4">
			{#if auditState === 'loading'}
				<p class="text-xs text-sc-ink3">Loading…</p>
			{:else if auditState === 'error'}
				<div role="alert" class="flex flex-wrap items-center gap-2 text-sm text-amber-300">
					<p>Could not load recent changes.</p>
					<button type="button" class="terminal-button" on:click={loadAudit}>Retry history</button>
				</div>
			{:else if auditLog.length === 0}
				<p class="text-xs text-sc-ink3">No recent setting changes.</p>
			{:else}
				<ul class="divide-y divide-sc-line">
					{#each auditLog as entry}
						<li class="py-2 text-sm [overflow-wrap:anywhere]">
							<div class="flex flex-wrap items-baseline gap-x-2">
								<span class="text-sc-ink">{entry.id}</span>
								<span class="text-sc-ink3 text-xs">{fmtWhen(entry.at)}</span>
								<span class="text-sc-ink3 text-xs">by {entry.actor}</span>
							</div>
							<div class="mt-0.5 text-xs text-sc-ink2">
								<span class="text-sc-ink3">{str(entry.from)}</span>
								<span class="mx-1 text-sc-ink3">→</span>
								<span class="text-sc-ink">{str(entry.to)}</span>
							</div>
						</li>
					{/each}
				</ul>
			{/if}
		</div>
	</div>
</div>
