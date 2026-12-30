<script lang="ts">
	const PIPELINE_STAGES = [
		{
			num: '01',
			title: 'Research',
			summary: 'Start with a built-in strategy, write rules, or connect an AI provider for research.',
			badge: 'Your choice',
		},
		{
			num: '02',
			title: 'Backtest & Gauntlet',
			summary: 'Quick Screen checks the basics. The Gauntlet tests costs, changing markets and overfitting.',
			badge: 'Historical',
		},
		{
			num: '03',
			title: 'Paper Trading',
			summary: 'Passing strategies trade simulated funds at market prices. No exchange orders are sent.',
			badge: 'Play money',
		},
		{
			num: '04',
			title: 'Exchange (optional)',
			summary: 'Testnet simulates orders. Mainnet uses real funds, including during reduced-size probation.',
			badge: 'Locked by default',
		},
	];

	const CHECKLIST = [
		{
			title: 'Pick your trading mode',
			detail: 'Paper Trading needs no exchange account. You can review wallet and network settings later.',
		},
		{
			title: 'Connect an AI provider (optional)',
			detail: 'Skip this step for manual backtests. Agents and chat need a connected model.',
		},
		{
			title: 'Check starter market data',
			detail: 'Try the bundled BTC example offline or download history for other markets.',
		},
	];
</script>

<div class="space-y-6" data-testid="wizard-step-welcome">
	<div class="rounded-lg border border-emerald-500/25 bg-emerald-500/[0.05] px-4 py-3.5 flex items-start gap-3">
		<span
			class="mt-0.5 w-5 h-5 rounded-full bg-emerald-500/20 border border-emerald-500/40 text-emerald-400 flex items-center justify-center text-xs flex-shrink-0"
			aria-hidden="true"
		>
			✓
		</span>
		<div class="space-y-1">
			<p class="text-[13px] font-medium text-sc-ink">
				New workspaces start in a safe sandbox by default.
			</p>
			<p class="text-xs text-sc-ink2 leading-relaxed">
				Try the offline BTC example without a wallet or AI provider. You choose when to load prices and run the test. No orders are sent. Resume setup in Settings.
			</p>
		</div>
	</div>

	<section aria-labelledby="welcome-pipeline-heading" class="space-y-2.5">
		<div class="flex items-baseline justify-between gap-2">
			<h3 id="welcome-pipeline-heading" class="font-plex-cond text-[11px] font-semibold uppercase tracking-[0.1em] text-sc-ink3">
				How Forven takes an idea from scratch to trading
			</h3>
		</div>
		<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
			{#each PIPELINE_STAGES as stage (stage.num)}
				<div class="rounded-md border border-sc-line bg-sc-bg/80 p-3 flex flex-col justify-between gap-2">
					<div class="space-y-1">
						<div class="flex items-center justify-between gap-2">
							<span class="font-plex-mono text-[11px] text-sc-ink3">{stage.num}</span>
							<span class="font-plex-cond text-[10px] uppercase tracking-[0.08em] px-1.5 py-0.5 rounded border border-sc-line2 text-sc-ink3">
								{stage.badge}
							</span>
						</div>
						<p class="text-[13px] font-semibold text-sc-ink">{stage.title}</p>
						<p class="text-[11.5px] text-sc-ink2 leading-relaxed">{stage.summary}</p>
					</div>
				</div>
			{/each}
		</div>
	</section>

	<section aria-labelledby="welcome-plan-heading" class="rounded-md border border-sc-line bg-sc-panel2/60 p-4 space-y-3">
		<h3 id="welcome-plan-heading" class="font-plex-cond text-[11px] font-semibold uppercase tracking-[0.1em] text-sc-ink3">
			What we’ll set up together
		</h3>
		<ol class="space-y-2.5">
			{#each CHECKLIST as item, idx (item.title)}
				<li class="flex items-start gap-3">
					<span class="w-5 h-5 rounded-full border border-sc-line2 bg-sc-bg text-[11px] font-plex-mono text-sc-ink2 flex items-center justify-center flex-shrink-0 mt-0.5">
						{idx + 1}
					</span>
					<div class="min-w-0">
						<p class="text-[12.5px] font-medium text-sc-ink">{item.title}</p>
						<p class="text-[11.5px] text-sc-ink3 leading-relaxed">{item.detail}</p>
					</div>
				</li>
			{/each}
		</ol>
	</section>

	<p class="text-xs text-sc-ink3">
		Review your settings or reopen this guide anytime from
		<span class="text-sc-ink2">Settings → Overview</span>.
	</p>
</div>
