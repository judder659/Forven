<script lang="ts">
	import AgentIcon from '$lib/components/agents/AgentIcon.svelte';
	import { onMount } from 'svelte';
	import SettingsSearch from '$lib/components/settings/shell/SettingsSearch.svelte';
	import { getSettingsAuditLog, getForvenDashboard, type ForvenDashboardResponse, type SettingsAuditEntry } from '$lib/api';
	import { effectiveRiskReport } from '$lib/settings/effective';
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
	// The form's Testnet default can coexist with an external Mainnet wallet.
	$: onMainnet = effectiveRiskReport(settings)?.on_mainnet;
	$: network = onMainnet === true ? 'Mainnet' : onMainnet === false ? 'Testnet' : 'Unknown';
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
		const savedMainnetArmed = settings.hyperliquid_testnet === false && mainnetArmed;
		if (exchange === 'hyperliquid' && (settings.trading_mode !== 'paper' || savedMainnetArmed || (liveStrategies ?? 0) > 0 || (liveBots ?? 0) > 0)) {
			const wallet = settings.hyperliquid_wallet as string | undefined;
			const apiAddr = settings.hyperliquid_api_address as string | undefined;
			const hasKey = settings.hyperliquid_has_key as boolean | undefined;
			if (!wallet && !apiAddr && !hasKey) {
				issues.push({
					key: 'hl-creds',
					label: 'No Hyperliquid credentials are saved in Settings.',
					area: 'hyperliquid',
					id: 'hyperliquid.actual_wallet_address',
				});
			}
		}

		return issues;
	})();
</script>

<div class="overview">
	<div class="work-card search">
		<div class="min-w-0 flex-1 basis-64">
			<h2>Jump to a setting</h2>
			<SettingsSearch />
		</div>
		<button
			type="button"
			on:click={openWizard}
			class="work-button"
		>
			<AgentIcon name="setup" /> Open setup wizard
		</button>
	</div>

	{#if statusFailed}
		<div class="flex flex-wrap items-center gap-2 text-sm text-amber-300" role="alert">
			<p>Runtime status is unavailable. Check the connection before trading.</p>
			<button type="button" class="terminal-button" on:click={loadStatus}>Retry status</button>
		</div>
	{/if}
	<!-- Daily-control tiles -->
	<div class="statuses">
		<button
			type="button"
			aria-label="Open system settings (status: {systemStatus ?? 'unknown'})"
			on:click={() => jumpTo('system')}
			class="bg-sc-panel px-4 py-3 text-left hover:bg-sc-panel2 transition-colors"
		>
			<div class="area"><AgentIcon name="tasks" />System</div>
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
			<div class="area"><AgentIcon name="overview" />Real money · exchange network</div>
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
					New Mainnet entries are blocked until armed.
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
			<div class="area"><AgentIcon name="setup" />Kill Switch</div>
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
			<div class="area"><AgentIcon name="brief" />Automation</div>
			<div class="mt-1 text-lg font-bold text-sc-ink">
				{systemMode ? SYSTEM_MODE_LABELS[systemMode] ?? systemMode : missingStatus}
			</div>
			<div class="mt-1 text-xs text-sc-ink3">How much runs on its own.</div>
		</button>
	</div>

	<div class="changes">
	<!-- Needs configuration -->
	<div class="terminal-card">
		<div class="work-card-heading">
			<h3 class="text-[15px] font-semibold">Needs configuration</h3>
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
								class="issue"
							>
								{issue.label}<AgentIcon name="chevron" />
							</button>
						</li>
					{/each}
				</ul>
			{/if}
		</div>
	</div>

	<!-- Recently changed -->
	<div class="terminal-card">
		<div class="work-card-heading">
			<h3 class="text-[15px] font-semibold">Recently changed</h3>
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
</div>

<style>
	.overview { display: grid; grid-template-columns: minmax(0,1fr); gap: 16px; }
	.search { padding: 16px; display: flex; flex-wrap: wrap; align-items: flex-end; gap: 12px; background: linear-gradient(115deg,#15283f,#101824); }
	h2 { font-size: 16px; font-weight: 600; margin-bottom: 9px; }
	.statuses, .changes { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%,195px),1fr)); gap: 12px; }
	.statuses > * { display: flex; flex-direction: column; border: 1px solid #253146; border-radius: 13px; background: #101824; gap: 4px; padding: 16px; }
	.statuses > *:hover { background: #182538; border-color: #395779; }
	.statuses .area { font-size: 13px; font-weight: 500; display: flex; align-items: center; gap: 8px; color: #c1d3ec; }
	.area :global(svg) { color: #8dbfff; }
	.statuses .text-lg { font-size: 18px; font-weight: 600; line-height: 1.3; }
	.changes { grid-template-columns: repeat(auto-fit, minmax(min(100%,350px),1fr)); gap: 16px; align-items: start; }
	.issue { display: flex; gap: 8px; width: 100%; align-items: center; justify-content: space-between; padding: 10px 12px; border-radius: 8px; font-size: 13px; color: #c4d9f7; text-align: left; background: #182538; }
	.issue:hover { background: #20314a; color: white; }
</style>
