<script lang="ts">
	import type { DataJob } from '$lib/api/dataManagerTypes';
	import { providerLabel } from '$lib/utils/agentsHub/agents';

	export let tradingMode: 'paper' | 'hyperliquid' = 'paper';
	export let hyperliquidConfigured = false;
	export let hyperliquidTestnet: boolean | null = true;
	export let connectedProviderIds: string[] = [];
	export let datasetCount = 0;
	export let starterJobs: DataJob[] = [];
	export let starterStatusUnavailable = false;
	export let finishing = false;
	export let onJumpToStep: (index: number) => void;
	export let onLaunchRoute: (href: string) => void;

	$: aiReady = connectedProviderIds.length > 0;
	$: queued = starterJobs.filter(job => job.status === 'queued').length;
	$: running = starterJobs.filter(job => job.status === 'running').length;
	$: completed = starterJobs.filter(job => job.status === 'succeeded').length;
	$: stopped = starterJobs.length - queued - running - completed;
	$: dataReady = starterJobs.length ? !starterStatusUnavailable && completed === starterJobs.length : datasetCount > 0;

	$: connectedNames = connectedProviderIds.map((id) => providerLabel(id)).join(', ');

	$: LAUNCH_ACTIONS = [
		{
			href: '/backtest/new?example=1',
			title: 'Run a Manual Backtest',
			badge: 'Start here',
			description: 'Try a built-in strategy with local or bundled BTC history. No AI provider or exchange account required.',
		},
		...(!dataReady ? [{
			href: starterJobs.length ? '/data/jobs' : '/data/setup',
			title: starterJobs.length ? 'Check download progress' : 'Set up market data',
			badge: 'More markets',
			description: 'Choose a market data preset or check your active downloads.',
		}] : []),
		{
			href: '/lab',
			title: 'Open The Forge',
			badge: aiReady ? 'AI research' : 'Browse strategies',
			description: aiReady ? 'Submit an idea for research.' : 'Explore the pipeline. Connect a provider for AI research.',
		},
		{
			href: '/',
			title: 'Go to Dashboard',
			badge: 'Overview',
			description: 'See your workspace overview, system status, and paper trading portfolio.',
		},
	];
</script>

<div class="space-y-6" data-testid="wizard-step-ready">
	<div class="rounded-lg border border-emerald-500/30 bg-emerald-500/[0.06] p-4 flex items-start gap-3">
		<span
			class="mt-0.5 w-6 h-6 rounded-full bg-emerald-500/20 border border-emerald-500/40 text-emerald-400 flex items-center justify-center text-xs flex-shrink-0"
			aria-hidden="true"
		>
			✓
		</span>
		<div class="space-y-1">
			<h3 class="text-[14px] font-semibold text-sc-ink">
				{aiReady ? 'Your Forven workspace is ready!' : 'Your workspace is set up for exploring'}
			</h3>
			<p class="text-xs text-sc-ink2 leading-relaxed">
				{#if aiReady}
					Connected to {connectedNames}. Check market data below before starting a test.
				{:else}
					Try the manual backtest below with bundled historical prices. You can connect AI later in Agents → Setup.
				{/if}
			</p>
		</div>
	</div>

	<section aria-labelledby="ready-summary-heading" class="space-y-2">
		<h3 id="ready-summary-heading" class="font-plex-cond text-[11px] font-semibold uppercase tracking-[0.1em] text-sc-ink3">
			Setup summary
		</h3>
		<div class="rounded-lg border border-sc-line divide-y divide-sc-line bg-sc-bg/70">
			<!-- Trading mode -->
			<div class="px-4 py-3 flex items-center justify-between gap-3">
				<div class="flex items-center gap-3 min-w-0">
					<span class="w-5 h-5 rounded-full bg-emerald-500/15 border border-emerald-500/40 text-emerald-400 flex items-center justify-center text-[11px] flex-shrink-0" aria-hidden="true">✓</span>
					<div class="min-w-0">
						<p class="text-[12.5px] font-medium text-sc-ink">Trading mode</p>
						<p class="text-xs leading-relaxed text-sc-ink2">
							{#if hyperliquidTestnet === null}
								<strong class="text-amber-300">Network not confirmed. Check Settings → Exchange.</strong>
							{:else if hyperliquidConfigured}
								{tradingMode === 'paper' ? 'Paper guide · saved network unchanged' : 'Hyperliquid credentials saved'}
								<strong class={hyperliquidTestnet ? 'text-emerald-400' : 'text-red-400'}>
									{hyperliquidTestnet ? 'Testnet · simulated orders' : 'Mainnet · real funds'}
								</strong>
							{:else}
								Paper Trading · simulated funds
							{/if}
						</p>
					</div>
				</div>
				<button
					type="button"
					class="text-[11.5px] text-sc-ink3 hover:text-sc-ink flex-shrink-0"
					on:click={() => onJumpToStep(1)}
				>
					Edit
				</button>
			</div>

			<!-- AI Brain -->
			<div class="px-4 py-3 flex items-center justify-between gap-3">
				<div class="flex items-center gap-3 min-w-0">
					{#if aiReady}
						<span class="w-5 h-5 rounded-full bg-emerald-500/15 border border-emerald-500/40 text-emerald-400 flex items-center justify-center text-[11px] flex-shrink-0" aria-hidden="true">✓</span>
					{:else}
						<span class="w-5 h-5 rounded-full bg-amber-400/10 border border-amber-400/40 text-amber-300 flex items-center justify-center text-[11px] flex-shrink-0" aria-hidden="true">·</span>
					{/if}
					<div class="min-w-0">
						<p class="text-[12.5px] font-medium text-sc-ink">AI Brain</p>
						<p class="text-[11.5px] text-sc-ink3 break-words">
							{#if aiReady}
								Connected: {connectedNames}
							{:else}
								Optional for backtests
							{/if}
						</p>
					</div>
				</div>
				<button
					type="button"
					class="text-[11.5px] {aiReady ? 'text-sc-ink3 hover:text-sc-ink' : 'text-amber-300 hover:text-amber-200 font-medium'} flex-shrink-0"
					on:click={() => onJumpToStep(2)}
				>
					{aiReady ? 'Edit' : 'Connect now'}
				</button>
			</div>

			<!-- Market Data -->
			<div class="px-4 py-3 flex items-center justify-between gap-3">
				<div class="flex items-center gap-3 min-w-0">
					{#if dataReady}
						<span class="w-5 h-5 rounded-full bg-emerald-500/15 border border-emerald-500/40 text-emerald-400 flex items-center justify-center text-[11px] flex-shrink-0" aria-hidden="true">✓</span>
					{:else}
						<span class="w-5 h-5 rounded-full border border-sc-line2 text-sc-ink3 flex items-center justify-center text-[11px] flex-shrink-0" aria-hidden="true">○</span>
					{/if}
					<div class="min-w-0">
						<p class="text-[12.5px] font-medium text-sc-ink">Market data</p>
						<p class="text-[11.5px] text-sc-ink3 break-words">
							{#if starterJobs.length}
								{starterStatusUnavailable ? 'Last known starter downloads' : 'Starter downloads'} · {completed} of {starterJobs.length} complete
								{#if queued} · {queued} queued{/if}
								{#if running} · {running} running{/if}
								{#if stopped}<span class="text-amber-300"> · {stopped} failed or stopped</span>{/if}
								{#if dataReady} · Check coverage for your test.{/if}
							{:else if datasetCount > 0}
								{datasetCount} local price series stored. Check coverage for your test.
							{:else}
								Bundled example available
							{/if}
						</p>
					</div>
				</div>
				<button
					type="button"
					class="text-[11.5px] text-sc-ink3 hover:text-sc-ink flex-shrink-0"
					on:click={() => onJumpToStep(3)}
				>
					{dataReady ? 'Review' : 'Download'}
				</button>
			</div>
		</div>
	</section>

	<section aria-labelledby="ready-launchpad-heading" class="space-y-2.5">
		<h3 id="ready-launchpad-heading" class="font-plex-cond text-[11px] font-semibold uppercase tracking-[0.1em] text-sc-ink3">
			Where would you like to start?
		</h3>
		<div class="grid grid-cols-1 md:grid-cols-2 gap-2.5">
			{#each LAUNCH_ACTIONS as action (action.href)}
				<button
					type="button"
					disabled={finishing}
					data-testid="wizard-launch-{action.href === '/' ? 'dashboard' : action.href.split('?')[0].slice(1).replace('/', '-')}"
					class="rounded-lg border border-sc-line bg-sc-bg/70 hover:border-sc-ink/50 hover:bg-sc-panel2 p-3.5 text-left transition-all flex flex-col justify-between gap-2 focus:outline-none focus-visible:ring-1 focus-visible:ring-sc-ink3 disabled:opacity-50"
					on:click={() => onLaunchRoute(action.href)}
				>
					<div class="space-y-1">
						<span class="inline-block font-plex-cond text-[10px] uppercase tracking-[0.08em] px-1.5 py-0.5 rounded border border-sc-line2 text-sc-ink3">
							{action.badge}
						</span>
						<p class="text-[13px] font-semibold text-sc-ink pt-0.5">{action.title} →</p>
						<p class="text-[11.5px] text-sc-ink2 leading-relaxed">{action.description}</p>
					</div>
				</button>
			{/each}
		</div>
	</section>

	<p class="text-[11.5px] text-sc-ink3">
		Want Discord notifications, custom risk limits, or assistant profile preferences later? You’ll find them anytime under <span class="text-sc-ink2">Settings</span>.
	</p>
</div>
