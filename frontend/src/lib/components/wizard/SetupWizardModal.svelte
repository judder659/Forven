<script lang="ts">
	import { onMount, onDestroy, tick } from 'svelte';
	import { goto } from '$app/navigation';
	import {
		getForvenAuthProviders,
		reconcileAgentProviders,
		updateSettingsSection,
		type ForvenAuthProviderStatus,
	} from '$lib/api';
	import { getCatalog, getJob } from '$lib/api/dataManager';
	import type { DataJob } from '$lib/api/dataManagerTypes';
	import { addToast } from '$lib/stores/processTracker';
	import { effectiveRiskReport } from '$lib/settings/effective';
	import { wizardOpen, wizardStep, closeWizard, clearWizardResume } from '$lib/stores/setupWizard';
	import WizardStepRail, { type WizardRailStep } from './WizardStepRail.svelte';
	import WelcomeStep from './steps/WelcomeStep.svelte';
	import TradingModeStep from './steps/TradingModeStep.svelte';
	import AiBrainStep from './steps/AiBrainStep.svelte';
	import MarketDataStep from './steps/MarketDataStep.svelte';
	import ReadyStep from './steps/ReadyStep.svelte';

	export let settings: Record<string, unknown> = {};
	export let onSettingsUpdated: (() => Promise<void> | void) | undefined = undefined;

	type StepId = 'welcome' | 'trading' | 'ai' | 'data' | 'ready';

	interface StepMeta {
		id: StepId;
		label: string;
		subtitle: string;
		heading: string;
		description: string;
	}

	const STEPS: StepMeta[] = [
		{
			id: 'welcome',
			label: 'Welcome',
			subtitle: 'How Forven works',
			heading: 'Welcome to Forven',
			description: 'A quick, guided walkthrough to get your workspace ready safely.',
		},
		{
			id: 'trading',
			label: 'Trading Mode',
			subtitle: 'Paper or Hyperliquid',
			heading: 'Choose how you want to start',
			description: 'Paper Trading uses simulated funds. A wallet is optional.',
		},
		{
			id: 'ai',
			label: 'AI Brain',
			subtitle: 'Connect a model & pace',
			heading: 'Connect an AI provider',
			description: 'Optional for manual backtests. Connect a model to use AI research and chat.',
		},
		{
			id: 'data',
			label: 'Market Data',
			subtitle: 'Starter price history',
			heading: 'Starter market data',
			description: 'Use bundled historical prices or download additional markets.',
		},
		{
			id: 'ready',
			label: 'Ready to Go',
			subtitle: 'Summary & first steps',
			heading: 'Review & launch',
			description: 'Check your setup summary and pick where you’d like to start.',
		},
	];

	let tradingMode: 'paper' | 'hyperliquid' = Boolean(settings?.hyperliquid_has_key)
		? 'hyperliquid'
		: 'paper';
	let providers: ForvenAuthProviderStatus[] = [];
	let providersLoading = true;
	let providersPending = false;
	let dataStepVisited = false;
	let datasetCount = 0;
	let starterJobs: DataJob[] = [];
	let starterBusy = false;
	let starterStatusUnavailable = false;
	let starterTimer: ReturnType<typeof setTimeout> | undefined;
	let tracking = 0;
	let saveError = '';
	let retryRoute: string | undefined;
	let finishing = false;
	let walletBusy = false;
	let walletDirty = false;
	let networkMismatch = false;
	let discardAction: (() => void) | null = null;
	let skipConfirmOpen = false;
	let maxStepVisited = 0;

	$: if ($wizardStep > maxStepVisited) {
		maxStepVisited = $wizardStep;
	}

	async function refreshProviders(): Promise<void> {
		if (providersPending) return;
		providersPending = true;
		try {
			const response = await getForvenAuthProviders();
			const list = Array.isArray(response)
				? (response as unknown as ForvenAuthProviderStatus[])
				: (response?.providers ?? []);
			providers = list;
		} catch {
			// Keep prior snapshot on transient error.
		} finally {
			providersLoading = false;
			providersPending = false;
		}
	}

	async function checkInitialData(): Promise<void> {
		try {
			const catalog = await getCatalog({ stream: ['ohlcv'], state: ['fresh', 'late', 'breach', 'frozen'], limit: 1 });
			if (!dataStepVisited && typeof catalog?.total === 'number') {
				datasetCount = catalog.total;
			}
		} catch {
			// Non-fatal — MarketDataStep handles full check and error state.
		}
	}

	onMount(() => {
		void refreshProviders();
		void checkInitialData();
	});

	// Poll providers while the user is on the AI step so an OAuth completion in
	// another tab updates the UI automatically without manual refresh.
	let lastObservedStep = -1;
	let aiPollTimer: ReturnType<typeof setInterval> | null = null;

	function stopAiPoll(): void {
		if (aiPollTimer !== null) {
			clearInterval(aiPollTimer);
			aiPollTimer = null;
		}
	}

	$: if ($wizardStep !== lastObservedStep) {
		lastObservedStep = $wizardStep;
		skipConfirmOpen = false;
		saveError = '';
		stopAiPoll();
		if (STEPS[$wizardStep]?.id === 'ai') {
			void refreshProviders();
			aiPollTimer = setInterval(() => {
				void refreshProviders();
			}, 3000);
		}
	}

	onDestroy(() => {
		stopAiPoll();
		clearTimeout(starterTimer);
		tracking++;
	});

	$: step = STEPS[$wizardStep] ?? STEPS[0];
	$: hyperliquidConfigured = Boolean(settings?.hyperliquid_has_key);
	$: savedTestnet = settings?.hyperliquid_testnet;
	$: onMainnet = effectiveRiskReport(settings)?.on_mainnet;
	// A fresh paper setup starts on Testnet. An existing wallet needs an
	// explicit selection that agrees with the active network.
	$: existingWallet = hyperliquidConfigured || settings.hyperliquid_wallet
		|| settings.hyperliquid_api_address || settings.trading_mode === 'live';
	$: selectedTestnet = typeof savedTestnet === 'boolean' ? savedTestnet : existingWallet ? null : true;
	$: hyperliquidTestnet = onMainnet === null || onMainnet === selectedTestnet ? null : selectedTestnet;
	$: connectedProviderIds = providers
		.filter((p) => p?.status === 'active')
		.map((p) => String(p.provider));
	$: aiSatisfied = connectedProviderIds.length > 0;
	$: tradingSatisfied = tradingMode === 'paper' || hyperliquidConfigured;
	$: dataSatisfied = starterJobs.length
		? !starterStatusUnavailable && starterJobs.every(job => job.status === 'succeeded')
		: datasetCount > 0;

	$: stepsForRail = STEPS.map((s, idx): WizardRailStep => {
		let status: WizardRailStep['status'] = 'pending';
		if (s.id === 'welcome') {
			status = maxStepVisited > 0 ? 'complete' : 'pending';
		} else if (s.id === 'trading') {
			status = idx <= maxStepVisited && tradingSatisfied ? 'complete' : 'pending';
		} else if (s.id === 'ai') {
			status = aiSatisfied ? 'complete' : 'recommended';
		} else if (s.id === 'data') {
			status = dataSatisfied ? 'complete' : 'pending';
		} else if (s.id === 'ready') {
			status = 'pending';
		}
		return {
			id: s.id,
			label: s.label,
			subtitle: s.subtitle,
			status,
		};
	});

	$: nextButtonLabel = (() => {
		if (step.id === 'welcome') return 'Continue setup →';
		if (step.id === 'trading') {
			if (tradingMode === 'paper') return 'Continue with Paper Trading →';
			return hyperliquidConfigured ? 'Continue →' : 'Continue anyway →';
		}
		if (step.id === 'ai') {
			return aiSatisfied ? 'Continue →' : 'Skip for now →';
		}
		if (step.id === 'data') return 'Continue →';
		return 'Finish & open workspace';
	})();

	function checkDraft(action: () => void): void {
		if (finishing || walletBusy || starterBusy || discardAction) return;
		if (walletDirty) {
			discardAction = action;
			void tick().then(() => dialog?.querySelector<HTMLElement>('[data-wallet-keep]')?.focus());
		} else {
			action();
		}
	}

	function discardChanges(): void {
		const action = discardAction;
		discardAction = null;
		walletDirty = false;
		action?.();
	}

	function goTo(index: number): void {
		if (index < 0 || index >= STEPS.length || index === $wizardStep) return;
		checkDraft(() => {
			skipConfirmOpen = false;
			wizardStep.set(index);
		});
	}

	function handleDataStatusChange(count: number): void {
		dataStepVisited = true;
		datasetCount = count;
	}

	// Keep the batch identity here so changing steps can't turn an unrelated
	// download into progress, or stop following the starter jobs.
	function trackStarters(created: DataJob[]): void {
		tracking++;
		starterJobs = created;
		starterStatusUnavailable = false;
		scheduleStarterCheck();
	}

	const pending = (job: DataJob) => job.status === 'queued' || job.status === 'running';
	function scheduleStarterCheck(): void {
		clearTimeout(starterTimer);
		if (starterJobs.some(pending)) starterTimer = setTimeout(refreshStarters, 3000);
	}

	async function refreshStarters(): Promise<void> {
		clearTimeout(starterTimer);
		const request = ++tracking;
		let unavailable = false;
		const refreshed = await Promise.all(starterJobs.map(async job => {
			if (!pending(job)) return job;
			try {
				const next = await getJob(job.id);
				if (next.id === job.id) return next;
			} catch { /* Retain the last known state with a warning and retry. */ }
			unavailable = true;
			return job;
		}));
		if (request !== tracking) return;
		starterStatusUnavailable = unavailable;
		starterJobs = refreshed;
		scheduleStarterCheck();
	}

	async function tryExample(): Promise<void> {
		// Keep the resume marker. The editor still requires explicit load and Run.
		closeWizard();
		try {
			await goto('/backtest/new?example=1');
		} catch {
			addToast('Could not open the offline example. Try again from Setup.', 'error');
		}
	}

	async function completeWizard(targetRoute?: string): Promise<void> {
		if (finishing || walletBusy || starterBusy || discardAction) return;
		saveError = '';
		retryRoute = targetRoute;
		finishing = true;
		try {
			if (aiSatisfied) {
				try {
					await reconcileAgentProviders();
				} catch {
					// Best-effort — agents also fall back at runtime.
				}
			}
			await updateSettingsSection('ui', {
				setup_wizard_completed_at: new Date().toISOString(),
			});
			await onSettingsUpdated?.();
		} catch {
			saveError = 'Could not save setup progress. You can retry from this step.';
			finishing = false;
			return;
		}
		clearWizardResume();
		closeWizard();
		finishing = false;
		if (targetRoute) {
			try {
				await goto(targetRoute);
			} catch {
				// Non-fatal in test environments without a live router.
			}
		}
	}

	function requestSkipAll(): void {
		checkDraft(() => void skipAll());
	}

	async function skipAll(): Promise<void> {
		if (aiSatisfied) {
			void completeWizard();
			return;
		}
		skipConfirmOpen = true;
		await tick();
		dialog?.querySelector<HTMLElement>('[data-testid="wizard-skip-confirm"] button')?.focus();
	}

	let dialog: HTMLDivElement;
	let prior: HTMLElement | null = null;
	onMount(() => {
		prior = document.activeElement as HTMLElement;
		return () => prior?.focus();
	});
	async function focusHeading() {
		await tick();
		dialog?.querySelector<HTMLElement>('#wizard-step-heading')?.focus();
		dialog?.querySelectorAll<HTMLElement>('.step-scroll, [data-step-body]').forEach((body) => {
			body.scrollTop = 0;
		});
	}
	$: if ($wizardOpen && $wizardStep >= 0) void focusHeading();

	function requestClose(): void {
		if (finishing || walletBusy || starterBusy) return;
		if (discardAction) discardAction = null;
		else if (skipConfirmOpen) {
			skipConfirmOpen = false;
			saveError = '';
		} else checkDraft(closeWizard);
	}

	function handleKeydown(event: KeyboardEvent): void {
		if (event.key === 'Tab' && dialog) {
			const stops = Array.from(dialog.querySelectorAll<HTMLElement>('button:enabled, a[href], input:enabled, select:enabled, textarea:enabled, [tabindex="0"]'))
				.filter(el => el.getClientRects().length && el.tabIndex >= 0);
			const idx = stops.indexOf(document.activeElement as HTMLElement);
			if (idx < 0 || (event.shiftKey ? idx === 0 : idx === stops.length - 1)) {
				event.preventDefault();
				stops[event.shiftKey ? stops.length - 1 : 0]?.focus();
			}
		}
		if (event.key === 'Escape' && $wizardOpen) {
			event.preventDefault();
			requestClose();
		}
	}

	function protectDraft(event: BeforeUnloadEvent): void {
		if (walletBusy || walletDirty) event.preventDefault();
	}
</script>

<svelte:window on:keydown={handleKeydown} on:beforeunload={protectDraft} />

{#if $wizardOpen}
	<div
		class="fixed inset-0 z-[100] flex items-center justify-center bg-sc-bg/85 backdrop-blur-[2px] p-3 sm:p-6"
		on:click|self={requestClose}
		role="presentation"
	>
		<div
			bind:this={dialog} role="dialog"
			aria-modal="true"
			aria-labelledby="wizard-step-heading"
			class="rounded-lg flex flex-col md:flex-row w-full max-w-5xl h-full max-h-[88vh] bg-sc-panel border border-sc-line shadow-2xl overflow-hidden"
		>
			<div class="hidden md:flex">
				<WizardStepRail
					steps={stepsForRail}
					activeIndex={$wizardStep}
					onSelect={goTo}
					onSkipAll={requestSkipAll}
				/>
			</div>

			<!-- Compact mobile step header -->
			<div class="md:hidden px-4 py-2.5 border-b border-sc-line bg-sc-panel2 flex items-center justify-between gap-3">
				<span class="font-plex-cond text-[11px] font-semibold uppercase tracking-[0.1em] text-sc-ink3">
					Step {$wizardStep + 1} of {STEPS.length} · {step.label}
				</span>
				<button
					type="button"
					class="text-[11px] text-sc-ink3 hover:text-sc-ink"
					on:click={requestSkipAll}
				>
					Skip setup
				</button>
			</div>

			<section class="flex-1 min-h-0 min-w-0 flex flex-col bg-sc-panel">
				<div class="step-scroll contents">
					<header class="flex items-start justify-between gap-4 px-6 py-4 border-b border-sc-line">
						<div class="min-w-0">
							<div class="hidden md:flex items-center gap-2">
								<span class="font-plex-mono text-[11px] text-sc-ink3">
									Step {$wizardStep + 1} of {STEPS.length}
								</span>
							</div>
							<h2 tabindex="-1" id="wizard-step-heading" class="text-[17px] font-semibold text-sc-ink tracking-[-0.01em] mt-0.5 focus:outline-none">
								{step.heading}
							</h2>
							<p class="text-xs text-sc-ink2 mt-0.5">{step.description}</p>
						</div>
						<button
							type="button"
							class="w-7 h-7 rounded-md flex items-center justify-center text-sc-ink3 hover:text-sc-ink hover:bg-sc-panel2 transition-colors focus:outline-none"
							disabled={finishing || walletBusy || starterBusy}
							on:click={requestClose}
							aria-label="Close setup guide"
							title="Close for now (resumes where you left off)"
						>
							✕
						</button>
					</header>

					<div data-step-body class="flex-1 min-h-0 overflow-y-auto px-6 py-5">
						{#if step.id === 'welcome'}
							<WelcomeStep />
						{:else if step.id === 'trading'}
							<TradingModeStep
								{settings}
								savedNetwork={hyperliquidTestnet}
								networkUnconfirmed={onMainnet === null}
								bind:networkMismatch
								bind:mode={tradingMode}
								bind:busy={walletBusy}
								bind:dirty={walletDirty}
								{checkDraft}
								{onSettingsUpdated}
							/>
						{:else if step.id === 'ai'}
							<AiBrainStep
								{providers}
								loading={providersLoading}
								{settings}
								onProvidersChanged={refreshProviders}
								{onSettingsUpdated}
							/>
						{:else if step.id === 'data'}
							<MarketDataStep onStatusChange={handleDataStatusChange} bind:starting={starterBusy}
								{starterJobs} onStarted={trackStarters} />
						{:else if step.id === 'ready'}
							<ReadyStep
								{tradingMode}
								{hyperliquidConfigured}
								hyperliquidTestnet={networkMismatch ? null : hyperliquidTestnet}
								{connectedProviderIds}
								{datasetCount}
								{starterJobs}
								{starterStatusUnavailable}
								{finishing}
								onJumpToStep={goTo}
								onLaunchRoute={(href) => void completeWizard(href)}
							/>
						{/if}
					</div>

					{#if skipConfirmOpen}
						<div
							class="px-6 py-3 border-t border-amber-500/30 bg-amber-500/[0.06] flex flex-wrap items-center justify-between gap-3"
							role="region"
							aria-label="Confirm skipping setup"
							data-testid="wizard-skip-confirm"
						>
							<p class="text-xs text-amber-200/90">
								Skip without connecting an AI provider? You can still explore and run manual backtests, and connect an AI provider anytime in <span class="font-medium text-sc-ink">Agents → Setup</span>.
							</p>
							<div class="flex flex-wrap items-center gap-2">
								<button
									type="button"
									class="terminal-button text-[12px]"
									on:click={() => {
										skipConfirmOpen = false;
										goTo(2);
									}}
								>
									Connect AI first
								</button>
								<button
									type="button"
									class="terminal-button-primary text-[12px]"
									disabled={finishing}
									data-testid="wizard-skip-confirm-yes"
									on:click={() => void completeWizard()}
								>
									{finishing ? 'Closing…' : 'Yes, skip for now'}
								</button>
							</div>
						</div>
					{/if}
				</div>

				{#if starterStatusUnavailable && (step.id === 'data' || step.id === 'ready')}
					<div role="status" class="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs text-amber-300">
						Starter download status unavailable. Showing the last update.
						<button type="button" class="terminal-button text-xs" on:click={refreshStarters}>Retry check</button>
					</div>
				{/if}
				{#if saveError}
					<div role="alert" class="flex flex-wrap items-center justify-between gap-2 border-t border-amber-500/30 px-4 py-3 text-xs text-amber-300">
						{saveError}
						<button type="button" class="terminal-button text-xs" on:click={() => void completeWizard(retryRoute)}>Retry</button>
					</div>
				{/if}
				{#if discardAction}
					<div class="shrink-0 border-t border-amber-500/30 bg-amber-500/[0.06] px-4 py-3" role="alert">
						<p class="text-xs font-medium text-amber-200">Discard unsaved wallet changes?</p>
						<div class="mt-2 flex flex-wrap gap-2">
							<button type="button" data-wallet-keep class="terminal-button text-xs" on:click={() => (discardAction = null)}>Keep editing</button>
							<button type="button" class="terminal-button text-xs text-red-300" on:click={discardChanges}>Discard changes</button>
						</div>
					</div>
				{:else}
				<footer class="flex shrink-0 flex-wrap items-center justify-between gap-3 px-6 py-3.5 border-t border-sc-line bg-sc-panel">
					{#if step.id === 'welcome'}
						<button type="button" class="terminal-button-primary text-[12px]" disabled={finishing}
							on:click={() => checkDraft(tryExample)}>Try the offline example</button>
					{:else}
						<button
							type="button"
							class="terminal-button text-[12px]"
							disabled={finishing || walletBusy || starterBusy}
							on:click={() => goTo($wizardStep - 1)}
						>
							← Back
						</button>
					{/if}
					<div class="flex min-w-0 items-center gap-2">
						{#if step.id === 'ready'}
							<button
								type="button"
								class="terminal-button-primary text-[12px]"
								disabled={finishing}
								data-testid="wizard-finish-btn"
								on:click={() => void completeWizard()}
							>
								{finishing ? 'Finishing…' : nextButtonLabel}
							</button>
						{:else}
							<button
								type="button"
								class="{step.id === 'welcome' ? 'terminal-button' : 'terminal-button-primary'} text-[12px]"
								disabled={finishing || walletBusy || starterBusy}
								data-testid="wizard-next-btn"
								on:click={() => goTo($wizardStep + 1)}
							>
								{nextButtonLabel}
							</button>
						{/if}
					</div>
				</footer>
				{/if}
			</section>
		</div>
	</div>
{/if}

<style>
	/* At high zoom the heading and footer can consume the entire dialog.
	   Scroll the heading with the step, keeping navigation reachable. */
	@media (max-width: 359px), (max-height: 540px) {
		.step-scroll {
			display: block;
			flex: 1;
			min-height: 0;
			overflow: auto;
			overflow-wrap: anywhere;
		}
		.step-scroll > header, .step-scroll > [data-step-body], footer {
			padding: 0.5rem;
			gap: 0.5rem;
		}
		.step-scroll > [data-step-body] {
			overflow: visible;
		}
	}
</style>
