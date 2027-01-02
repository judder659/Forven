<script lang="ts">
	import StrategyAllocation from '$lib/components/portfolio/StrategyAllocation.svelte';
	/**
	 * Live probation on the strategy page. In paper: the readiness checks and a
	 * Start button. In probation: the loud striped banner with size, ladder
	 * progress, the live record against its limits, and every manual control
	 * (change size, resume ladder, graduate, pause, demote).
	 */
	import { createEventDispatcher, onDestroy } from 'svelte';
	import {
		GO_LIVE_CONFIRM_PHRASE,
		PROBATION_CONFIRM_PHRASE,
		demoteProbation,
		getProbationStatus,
		grantNormalSizeException,
		reviewedTrialReady,
		reviewTrial,
		revokeNormalSizeException,
		type TrialFit,
		graduateProbation,
		pauseProbation,
		probationRefusal,
		reviewProbationCosts,
		setProbationSize,
		startProbation,
		type ProbationStatus,
	} from '$lib/api/probation';
	import { probationPermissions } from '$lib/utils/probation';
	import ProbationBadge from './ProbationBadge.svelte';
	import TypedConfirmDialog from './TypedConfirmDialog.svelte';

	export let strategyId: string;
	/** Changes when the page reloads the strategy (stage moves, trades close). */
	export let refreshKey = '';

	const dispatch = createEventDispatcher<{ changed: void; status: ProbationStatus | null }>();

	let status: ProbationStatus | null = null;
	let loadError: string | null = null;
	let loadedKey = '';
	let revision = 0;
	onDestroy(() => { revision += 1; });
	let busy = false;
	let actionError: string | null = null;
	let dialog: null | 'start' | 'graduate' | 'demote' = null;
	let fit: TrialFit | null = null;
    let fitError = '';
    let normalPhrase = '';
    let showChecks = false;
	let sizeInput: number | null = null;
	let editingSize = false;

	$: key = `${strategyId}|${refreshKey}`;
	$: if (strategyId && key !== loadedKey) {
		loadedKey = key;
		actionError = null;
		showChecks = false;
		void load();
	}

	function accept(next: ProbationStatus, target: string) {
		if (next?.strategy_id !== target || (next.record && next.record.strategy_id !== target)) {
			throw new Error('The reply did not match this strategy. Refresh its checks.');
		}
		status = next;
		loadError = null;
		dispatch('status', next);
	}

	async function load() {
		const target = strategyId;
		const stamp = ++revision;
        fit = null;
        fitError = '';
        normalPhrase = '';
        status = null;
		dialog = null;
		loadError = null;
		editingSize = false;
		busy = false;
		dispatch('status', null);
		try {
			const next = await getProbationStatus(target);
			if (stamp === revision && target === strategyId) {
                accept(next,target);
                if (next.shared_pool_active && ['paper','paper_trading'].includes(next.stage)) {
                    try {
                        const review = await reviewTrial(target, next);
                        if (stamp === revision && target === strategyId) {
                            if (review.status !== next) accept(review.status, target);
                            fit = review.fit;
                        }
                    } catch (error) {
                        if (stamp === revision) fitError = error instanceof Error ? error.message : 'Could not verify size';
                    }
                }
            }
		} catch (error) {
			if (stamp !== revision || target !== strategyId) return;
			loadError = error instanceof Error ? error.message : 'Could not read live eligibility';
		}
	}

	async function exceptionAction(revoke: boolean) {
        const target = strategyId;
        const quote = fit;
        if (busy || !status || target !== status.strategy_id) return;
        busy = true;
        const stamp = ++revision;
        try {
            if (revoke) await revokeNormalSizeException(target);
            else if (quote && quote.strategy_id === target && quote.fit === 'normal_only') {
                await grantNormalSizeException(target,{
                    terms: quote.terms, account_scope: quote.account_scope, strategy_version: quote.strategy_version,
                    max_loss_usd: quote.normal_stress_risk_usd, ttl_hours: 72, confirm: normalPhrase
                });
            }
            if (stamp === revision && target === strategyId) await load();
        } catch (error) {
            if (stamp === revision && target === strategyId) {
                actionError = error instanceof Error ? error.message : 'Authorization failed';
                await load();
            }
        } finally {
            if (stamp === revision) busy = false;
        }
    }

    async function run(action: () => Promise<ProbationStatus>, after?: () => void) {
		if (busy || !status || status.strategy_id !== strategyId) return;
		const target = strategyId;
		const stamp = ++revision;
		busy = true;
		actionError = null;
		try {
			const next = await action();
			if (stamp !== revision || target !== strategyId) return;
			accept(next, target);
			after?.();
			dispatch('changed');
		} catch (error) {
			if (stamp !== revision || target !== strategyId) return;
			const refusal = probationRefusal(error);
			actionError = refusal
				? [refusal.message, ...refusal.checks.filter(c => c.ok !== true && !refusal.message.includes(c.detail)).map(c => `${c.label} — ${c.detail}`)].join(' · ')
				: error instanceof Error ? error.message : 'Request failed. Check the current status before retrying.';
			// A stale confirmation must never be replayed against changed evidence.
			await load();
		} finally {
			if (stamp === revision) busy = false;
		}
	}

	function reviewCosts() {
		const version = status?.live?.evidence_version;
		if (version) void run(() => reviewProbationCosts(strategyId, version));
	}

	const closeDialog = () => { dialog = null; actionError = null; };

	$: record = status?.record ?? null;
	$: sharedPoolLive = Boolean(status?.shared_pool_active && status?.stage === 'live_graduated');
	$: trial = status?.first_live_trial ?? null;
	$: rMetrics = status?.r_metrics ?? null;
	$: canSettle = sharedPoolLive && trial?.state === 'pending_trial' && trial.completed_cycles >= trial.required_cycles;
	$: fitReady = reviewedTrialReady(status, fit);
    $: inProbation = Boolean(!sharedPoolLive && status?.in_probation && record);
	$: entry = status?.entry ?? null;
	$: isPaper = status?.stage === 'paper' || status?.stage === 'paper_trading';
	$: live = status?.live ?? null;
	$: ladder = status?.ladder;
	$: graduateAt = ladder?.graduate_trades;
	$: progressPct = live && graduateAt ? Math.min(100, (live.live_trades / graduateAt) * 100) : 0;
	$: permits = probationPermissions(status);
	$: failing = permits.entry.failing;
	$: gradFailing = permits.graduation.failing;
	$: gradBlocked = !permits.graduate;
	$: validSize = sizeInput != null && Number.isFinite(sizeInput) && sizeInput > 0 && sizeInput < 100 && sizeInput <= permits.maxSize;
	$: automation = status?.automation;
	$: automationSummary = !automation ? 'Refresh to check automation settings.'
		: status?.shared_pool_active ? `Automatic entry is ${automation.auto_entry ? 'on' : 'off'}. Automatic return to paper is ${automation.auto_demote ? 'on' : 'off'}.`
		: !automation.auto_entry && !automation.auto_graduate ? 'Automatic entry, size increases and graduation are off.'
		: `Automatic entry and size increases ${automation.auto_entry ? 'on' : 'off'}. Automatic graduation ${automation.auto_graduate ? 'on' : 'off'}. Enabled actions run without another confirmation.`;
	$: lastEvent = record?.history?.length ? record.history[record.history.length - 1] : null;

	function pct(value: number | null | undefined, digits = 2, signed = false): string {
		if (value === null || value === undefined || !Number.isFinite(value)) return '—';
		return `${signed && value > 0 ? '+' : ''}${value.toFixed(digits)}%`;
	}

	function when(value: string | null | undefined): string {
		if (!value) return '—';
		const date = new Date(value);
		return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
	}
</script>

{#snippet costReview()}
	{#if live?.cost_reviews_pending && live.evidence_version && (record?.state === 'active' || record?.state === 'paused' || (sharedPoolLive && record?.state === 'graduated'))}
		<div class="flex flex-wrap items-center gap-2 text-xs text-sc-ink2">
			<button class="rounded border border-sc-line px-2 py-1 text-sc-ink disabled:opacity-50" disabled={busy} on:click={reviewCosts}>
				Check netted costs ({live.cost_reviews_pending})
			</button>
			<span class="min-w-48 flex-1">Match fills, fees and funding against wallet history.{#if !sharedPoolLive} Verified results can count toward automatic size increases if enabled.{/if}</span>
		</div>
	{/if}
	{#if status?.cost_review}
		<div role="status" class="text-xs text-sc-ink2">
			Verified costs for {status.cost_review.verified} {status.cost_review.verified === 1 ? 'trade' : 'trades'}.
			{#if status.cost_review.held.length}
				{status.cost_review.held.length} still {status.cost_review.held.length === 1 ? 'needs' : 'need'} review. Check the recorded fills and funding for the shared position. Reasons include {Array.from(new Set(status.cost_review.held)).join(', ')}.
			{/if}
		</div>
	{/if}
{/snippet}

<div class="min-w-0 [overflow-wrap:anywhere]">
{#if actionError}
	<div role="alert" class="mt-2 rounded border border-red-800 bg-red-900/20 px-2.5 py-1.5 text-xs text-red-300">{actionError}</div>
{/if}
{#if status?.entry_block}
	<div role="status" class="mt-2 text-xs text-amber-200">New entries blocked. {status.entry_block}</div>
{/if}
{#if loadError}
	<div role="alert" class="mt-2 rounded border border-sc-line bg-sc-panel px-3 py-2 text-xs text-sc-ink2" data-testid="probation-panel-error">
		Live eligibility unavailable. {loadError}
		<button type="button" class="ml-1 underline" on:click={load}>Retry</button>
	</div>
{:else if !status}
	<div role="status" class="mt-2 text-xs text-sc-ink2">Checking live eligibility…</div>
{:else if status && sharedPoolLive}
	<section class="mt-2 grid gap-2 rounded-lg border border-emerald-600/50 bg-emerald-950/20 p-3" data-testid="shared-pool-live-panel">
		<div class="flex flex-wrap items-center gap-2">
			<span class="rounded border border-emerald-500/60 bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-200">
				{#if record?.state === 'paused'}
					Live · Paused
				{:else if record?.state === 'demoting'}
					Returning to paper
				{:else if trial && trial.state === 'pending_trial'}
					First-Live Check · {trial.tier_pct}%
				{:else if trial && trial.state === 'awaiting_normal_exception'}
					Normal-Size Confirm Needed
				{:else}
					Live · Shared Pool
				{/if}
			</span>
			<span class="text-[13px] font-semibold text-sc-ink">
				{#if record?.state === 'paused'}
					New live entries paused
				{:else if record?.state === 'demoting'}
					Returning to paper after open trade exits
				{:else if trial && trial.state === 'pending_trial'}
					Execution check · {trial.completed_cycles}/{trial.required_cycles} settled at {trial.tier_pct}% of normal size
				{:else if trial && trial.state === 'awaiting_normal_exception'}
					Smaller trial tiers fall below $12 minimum — confirm normal size to run the 1-trade check
				{:else}
					{status.entry_block ? 'Shared capital · Entry held' : 'Shared capital · Normal strategy size'}
				{/if}
			</span>
		</div>
		{#if rMetrics && rMetrics.cycles > 0}
			<div class="flex flex-wrap gap-3 text-[11px] font-plex-mono text-sc-ink2">
				<span>Cum R: <b class={rMetrics.cumulative_r < 0 ? 'text-red-300' : 'text-emerald-300'}>{rMetrics.cumulative_r >= 0 ? '+' : ''}{rMetrics.cumulative_r}R</b></span>
				<span>Peak DD: <b>{rMetrics.max_drawdown_r}R</b></span>
				{#if rMetrics.warnings.length}
					<span class="text-amber-300">{rMetrics.warnings.join(' · ')}</span>
				{/if}
			</div>
		{/if}
		{#key strategyId}<StrategyAllocation {strategyId} />{/key}
		{#if live}
			<div class="grid grid-cols-2 gap-x-4 gap-y-1 text-[12px] sm:grid-cols-4">
				<div>
					<span class="text-sc-ink3">Live result</span>
					<div class="font-plex-mono {(live.live_return_pct ?? 0) < 0 ? 'text-red-300' : 'text-sc-ink'}">{live.live_return_pct == null ? '—' : pct(live.live_return_pct, 2, true)}</div>
				</div>
				<div><span class="text-sc-ink3">Closed live trades</span><div class="font-plex-mono text-sc-ink">{live.closed_trades ?? live.live_trades}</div></div>
				<div><span class="text-sc-ink3">Open positions</span><div class="font-plex-mono text-sc-ink">{status.open_positions ?? 0}</div></div>
				<div><span class="text-sc-ink3">Pool risk cap</span><div class="font-plex-mono text-sc-ink"><a href="/risk#budget" class="underline">View current limits</a></div></div>
			</div>
		{/if}
		{@render costReview()}
		{#if status.normal_size_exception}
            <button type="button" disabled={busy} class="text-xs text-amber-200 underline" on:click={() => exceptionAction(true)}>Revoke normal-size permission</button>
        {/if}
        {#if canSettle}
            <button type="button" disabled={busy} class="text-xs text-emerald-200 underline" on:click={() => dialog='graduate'}>Review verified execution for normal size</button>
        {/if}
        {#if record && record.state !== 'demoting'}
			<div class="flex flex-wrap items-center gap-2">
				<button type="button" class="rounded border border-sc-line px-2.5 py-1 text-[12px] text-sc-ink2 hover:bg-sc-raise" disabled={busy}
					on:click={() => run(() => pauseProbation(strategyId, record?.state !== 'paused'))}>{record.state === 'paused' ? 'Resume entries' : 'Pause entries'}</button>
				<button type="button" class="rounded border border-red-700 bg-red-900/30 px-2.5 py-1 text-[12px] text-red-100 hover:bg-red-900/50" disabled={busy}
					on:click={() => { actionError = null; dialog = 'demote'; }}>Return to paper</button>
			</div>
		{/if}
	</section>
{:else if status && inProbation && record}
	<section
		class="mt-2 grid gap-2 rounded-lg border-2 border-amber-400/70 bg-[repeating-linear-gradient(135deg,rgba(251,191,36,0.10)_0_14px,rgba(251,191,36,0.03)_14px_28px)] p-3"
		data-testid="probation-panel"
	>
		<div class="flex flex-wrap items-center gap-2">
			<ProbationBadge state={record.state} sizePct={record.size_pct} />
			<span class="text-[13px] font-semibold text-amber-100">
				{#if record.state === 'demoting'}
					Being demoted to paper: no new entries; the open trade runs to its exit
				{:else if record.state === 'paused'}
					Live on probation, paused: no new entries
				{:else}
					Trading live with real money at {record.size_pct == null ? 'an unconfirmed percentage' : Math.round(record.size_pct) + '%'} of normal size
				{/if}
			</span>
			{#if record.size_locked}
				<span class="rounded border border-sc-line px-1.5 py-0.5 text-[10px] text-sc-ink2" title="Set by hand; the ladder does not move it">size set by hand</span>
			{/if}
		</div>

		{#if live}
			<div class="text-xs text-sc-ink2">{automationSummary}</div>
			{#key strategyId}<StrategyAllocation {strategyId} />{/key}
			{#if live.unresolved_trades}
				<div class="text-xs text-amber-200" role="status">{live.unresolved_trades} of {live.closed_trades} closed trades need reconciliation. Size increases and graduation are blocked.</div>
			{/if}
			{@render costReview()}
			{#if live.prior_live_trades}
				<div class="text-xs text-sc-ink2">
					{live.prior_live_trades} earlier trades count toward loss limits. Only trades under the current approval earn larger positions.
					{#if live.probation_net_usd != null}
						Full probation result {pct(live.probation_return_pct, 2, true)} · {live.probation_net_usd.toLocaleString('en-US', { maximumFractionDigits: 6 })} USD net.
					{/if}
				</div>
			{/if}
			<div class="grid gap-1">
				<div class="flex flex-wrap items-baseline justify-between gap-2 text-[12px] text-sc-ink2">
					<span><span class="font-plex-mono text-sc-ink">{live.live_trades}</span> of {graduateAt ?? '—'} measured live trades for graduation review</span>
					{#if status.next_step}
						<span>{status.next_step.size_pct >= 100 ? 'Graduation review' : `${status.next_step.size_pct}% review`} at {status.next_step.at_trades} trades</span>
					{/if}
				</div>
				<div class="h-1.5 overflow-hidden rounded bg-sc-line" aria-hidden="true">
					<div class="h-full bg-amber-400" style="width: {progressPct}%"></div>
				</div>
			</div>
			<div class="grid grid-cols-2 gap-x-4 gap-y-1 text-[12px] sm:grid-cols-4">
				<div>
					<span class="text-sc-ink3">Live result</span>
					<div class="font-plex-mono {(live.live_return_pct ?? 0) < 0 ? 'text-red-300' : 'text-sc-ink'}">{live.live_return_pct == null ? 'Unknown' : pct(live.live_return_pct, 2, true)}</div>
					<div class="font-plex-mono {(live.live_net_usd ?? 0) < 0 ? 'text-red-300' : 'text-sc-ink2'}">{live.live_net_usd == null ? 'Net USD unknown' : `${live.live_net_usd.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 6 })} USD net`}</div>
				</div>
				<div><span class="text-sc-ink3">Drawdown / limit</span><div class="font-plex-mono text-sc-ink">{pct(live.live_drawdown_pct)} / {pct(live.drawdown_limit_pct)}</div></div>
				<div><span class="text-sc-ink3">Losing streak / limit</span><div class="font-plex-mono text-sc-ink">{live.losing_streak} / {live.losing_streak_limit ?? '—'}</div></div>
				<div><span class="text-sc-ink3">Open positions</span><div class="font-plex-mono text-sc-ink">{status.open_positions ?? '—'}</div></div>
			</div>
			{#if live.triggers.length}
				<div class="rounded border border-red-800 bg-red-900/25 px-2.5 py-1.5 text-[12px] text-red-200" data-testid="probation-triggers">
					<span class="font-semibold">Outside what the backtest predicted:</span>
					{#each live.triggers as trigger (trigger.key)}<div>• {trigger.label}: {trigger.detail}</div>{/each}
					{#if !status.automation.auto_demote}<div class="mt-1 text-red-300">Automatic demotion is off: demote by hand if you agree.</div>{/if}
				</div>
			{/if}
		{/if}

		{#if status.skips.length}
			<details class="text-[11px] text-sc-ink3">
				<summary class="cursor-pointer">{status.skips.length} skipped signal{status.skips.length === 1 ? '' : 's'} · a minimum order cannot increase the authorized size</summary>
				{#each status.skips.slice().reverse().slice(0, 5) as skip}
					<div class="font-plex-mono">{when(skip.at)} · {skip.asset ?? ''} · {skip.reason ?? ''}</div>
				{/each}
			</details>
		{/if}

		{#if lastEvent}
			<div class="text-[11px] text-sc-ink3">Entered {when(record.entered_at)} by {record.entered_by ?? '—'}{record.bypassed.length ? ` (bypassed: ${record.bypassed.join(', ')})` : ''} · last: {lastEvent.event.replace(/_/g, ' ')} {when(lastEvent.at)}</div>
		{/if}

		{#if record.state !== 'demoting'}
			{#each gradFailing as check (check.key)}
				<div class="text-xs text-amber-200">{check.label} — {check.detail}</div>
			{/each}
			{#if gradBlocked && !gradFailing.length && !status.entry_block}
				<div class="text-xs text-amber-200">Graduation checks are incomplete. <button type="button" class="underline" on:click={load}>Refresh checks</button></div>
			{/if}
			{#if status.size_increase_block}
				<div class="text-xs text-amber-200">Size increases blocked. {status.size_increase_block}</div>
			{/if}
			<div class="flex flex-wrap items-center gap-2">
				{#if editingSize}
					<span class="text-xs text-sc-ink2">Up to {permits.maxSize}% of normal size</span>
					<input type="number" aria-label="Percentage of normal size" min="0" max={permits.maxSize} step="any" bind:value={sizeInput} class="terminal-input w-20" data-testid="probation-size-input" />
					<span class="text-[12px] text-sc-ink3">%</span>
					<button type="button" class="rounded border border-amber-500/60 bg-amber-500/20 px-2.5 py-1 text-[12px] text-amber-100 disabled:opacity-40" disabled={busy || !validSize}
						on:click={() => run(() => setProbationSize(strategyId, Number(sizeInput)), () => (editingSize = false))}>Set size</button>
					<button type="button" class="rounded border border-sc-line px-2.5 py-1 text-[12px] text-sc-ink2" on:click={() => (editingSize = false)}>Cancel</button>
				{:else}
					<button type="button" class="rounded border border-sc-line px-2.5 py-1 text-[12px] text-sc-ink2 hover:bg-sc-raise" disabled={busy}
						on:click={() => { sizeInput = record?.size_pct ?? null; editingSize = true; }}>Change size</button>
					{#if record.size_locked}
						<button type="button" class="rounded border border-sc-line px-2.5 py-1 text-[12px] text-sc-ink2 enabled:hover:bg-sc-raise disabled:cursor-not-allowed disabled:opacity-75" disabled={busy || !permits.resumeLadder}
							title={permits.resumeLadder ? 'Use the size earned from verified trades' : status.size_increase_block || 'No permitted size step is available.'}
							on:click={() => run(() => setProbationSize(strategyId, null))}>Resume ladder</button>
					{/if}
				{/if}
				<button type="button" class="rounded border border-sc-line px-2.5 py-1 text-[12px] text-sc-ink2 hover:bg-sc-raise" disabled={busy}
					on:click={() => run(() => pauseProbation(strategyId, record?.state !== 'paused'))}>{record.state === 'paused' ? 'Resume entries' : 'Pause entries'}</button>
				<button type="button" class="rounded border border-emerald-600/60 bg-emerald-600/15 px-2.5 py-1 text-[12px] text-emerald-100 enabled:hover:bg-emerald-600/25 disabled:cursor-not-allowed disabled:border-sc-line2 disabled:bg-sc-panel disabled:text-sc-ink2" disabled={busy || gradBlocked}
					title={gradFailing.length ? gradFailing.map((c) => `${c.label}: ${c.detail}`).join('\n') : gradBlocked ? status.entry_block || 'Waiting for graduation checks' : 'All graduation checks pass'}
					on:click={() => { actionError = null; dialog = 'graduate'; }}>Graduate to full size{gradBlocked ? ' (blocked)' : ''}</button>
				<button type="button" class="rounded border border-red-700 bg-red-900/30 px-2.5 py-1 text-[12px] text-red-100 hover:bg-red-900/50" disabled={busy}
					on:click={() => { actionError = null; dialog = 'demote'; }}>Demote to paper</button>
			</div>
		{/if}
	</section>
{:else if status && isPaper && entry}
	<section class="mt-2 grid gap-2 rounded-lg border border-sc-line bg-sc-panel px-3 py-2" data-testid="probation-entry">
        {#if status.shared_pool_active}
            <div class="grid gap-1 text-xs text-sc-ink2">
                {#if fit}
                    <p>Latest paper signal · {fit.asset} {fit.side} · Account {fit.account_scope.slice(0, 12)} · ${fit.equity_usd.toFixed(2)} equity · ${fit.sizing_basis_usd.toFixed(2)} sizing basis</p>
                    {#if fit.fit === 'neither_fits'}
                        <p class="text-amber-200">{fit.reason} Continue in paper or add funds and check again.</p>
                    {:else if fit.fit === 'normal_only'}
                        <p class="text-amber-200">Smaller orders fall below the minimum. Stay in paper, add funds, or authorize one real-money cycle without a reduced-size check. The projected order is ${fit.normal_notional_usd.toFixed(2)}. Stressed loss is ${fit.normal_stress_risk_usd.toFixed(2)}. Actual losses can be higher.</p>
                        {#if fit.active_exception}
                            <p>Authorized until {new Date(fit.active_exception.expires_at).toLocaleString()}.</p>
                        {:else}
                            <label>Type NORMAL SIZE to authorize this strategy for 72 hours
                                <input class="rounded border border-sc-line bg-sc-bg px-2 py-1" bind:value={normalPhrase}/>
                            </label>
                            <button type="button" class="justify-self-start rounded border border-amber-400 px-2 py-1 disabled:opacity-50" disabled={busy || normalPhrase !== 'NORMAL SIZE'} on:click={() => exceptionAction(false)}>Authorize one normal-size cycle</button>
                        {/if}
                    {:else}
                        <p>First live allocation · {fit.recommended_tier_pct}% of normal size. Each new signal is checked again.</p>
                    {/if}
                {:else}
                    <p>{fitError || 'Checking lot size and exits…'}</p>
                {/if}
                {#if fit?.active_exception || status.normal_size_exception}
                    <button type="button" disabled={busy} class="justify-self-start underline" on:click={() => exceptionAction(true)}>Revoke normal-size permission</button>
                {/if}
                <button type="button" disabled={busy} class="justify-self-start underline" on:click={load}>Refresh sizing</button>
            </div>
        {/if}
		<div class="flex flex-wrap items-center gap-2 text-[12px]">
			<span class="font-semibold text-sc-ink">{status.shared_pool_active ? 'First live execution' : 'Live probation'}</span>
			{#if permits.start && fitReady}
				<span class="rounded border border-emerald-600/60 bg-emerald-600/15 px-1.5 py-0.5 text-[10px] text-emerald-200">READY</span>
				<span class="text-sc-ink2">Walk-forward passed and {entry.confirmation.matched} paper trades were confirmed.</span>
			{:else if failing.length}
				<span class="text-sc-ink2">{failing.length} check{failing.length === 1 ? '' : 's'} not met yet · {entry.confirmation.matched} paper trade{entry.confirmation.matched === 1 ? '' : 's'} confirmed</span>
			{:else}
				<span class="text-sc-ink2">Entry has not been authorized. <button type="button" class="underline" on:click={load}>Refresh checks</button></span>
			{/if}
			<button type="button" class="text-[11px] text-sc-ink3 underline hover:text-sc-ink" on:click={() => (showChecks = !showChecks)}>{showChecks ? 'Hide checks' : 'Show checks'}</button>
			<span class="flex-1"></span>
			<button
				type="button"
				class="rounded border px-2.5 py-1 text-[12px] font-semibold disabled:cursor-not-allowed {permits.start ? 'border-amber-500/60 bg-amber-500/20 text-amber-100 hover:bg-amber-500/30' : 'border-sc-line2 bg-sc-bg text-sc-ink2'}"
				disabled={busy || !permits.start || !fitReady}
				title={permits.entry.warning ?? failing.map((c) => `${c.label}: ${c.detail}`).join('\n')}
				data-testid="probation-start"
				on:click={() => { actionError = null; dialog = 'start'; }}
			>{status.shared_pool_active ? 'Start live check' : permits.start ? 'Start probation' : 'Start probation (blocked)'}</button>
		</div>
		<p class="text-xs text-sc-ink2">
			{entry.home_coin ?? 'Home market'} · {entry.confirmation.matched}/{entry.need_trades ?? '—'} verified trades
			{#if entry.need_days} · {entry.paper_days == null ? '—' : Math.floor(entry.paper_days)} days (minimum {entry.need_days}){/if}
			· Net return {entry.paper_return_pct == null ? 'unknown' : pct(entry.paper_return_pct, 2, true)}. {automationSummary}
		</p>
		{#if permits.entry.warning}
			<p class="text-xs text-amber-200" role="status">{permits.entry.warning}</p>
		{/if}
		{#if !showChecks}
			{#each failing as block (block.key)}
				<div class="text-xs text-amber-200">{block.label} — {block.detail}</div>
			{/each}
		{/if}
		{#if showChecks}
			<div class="grid gap-0.5 text-[11px]">
				{#each entry.checks as check}
					<div class="flex gap-2">
						<span class={check.ok === true ? 'text-emerald-300' : check.ok === false ? 'text-red-300' : 'text-amber-300'}>{check.ok === true ? '✓' : check.ok === false ? '✗' : '…'}</span>
						<span class="text-sc-ink2">{check.label}</span>
						<span class="text-sc-ink3">{check.detail}</span>
					</div>
				{/each}
				{#each entry.notes as note}<div class="text-sc-ink3">{note}</div>{/each}
			</div>
		{/if}
	</section>
{:else if isPaper}
	<div class="mt-2 text-xs text-amber-200">Entry checks unavailable. <button type="button" class="underline" on:click={load}>Refresh checks</button></div>
{:else if status.stage === 'live_graduated' && record?.state === 'graduated' && !status.entry_block}
	<div class="mt-2 text-xs text-sc-ink2">Probation complete. <a class="underline" href="/live-trades">Review live positions and entry controls</a></div>
{:else if !status.entry_block}
	<div class="mt-2 text-xs text-sc-ink2">Review the current stage and <button type="button" class="underline" on:click={load}>refresh probation checks</button>.</div>
{/if}
</div>

{#if dialog === 'start' && entry && permits.start && fitReady}
	<TypedConfirmDialog
		title={status?.shared_pool_active ? 'Start first live execution?' : 'Start live probation?'}
		phrase={PROBATION_CONFIRM_PHRASE}
		confirmLabel={status?.shared_pool_active ? 'Start live check' : 'Start probation'}
		message={`${strategyId} will trade with real money on ${entry.home_coin ?? 'the home market'} at a target of ${fit?.recommended_tier_pct ?? ladder?.start_size_pct ?? '—'}% of normal size. Verified paper trades ${entry.confirmation.matched}/${entry.need_trades ?? '—'}.${entry.need_days ? ` Minimum ${entry.need_days} days.` : ''} ${automationSummary}`}
		notes={fit ? [
			`Account ${fit.account_scope.slice(0, 12)} · $${fit.equity_usd.toFixed(2)} equity · ${fit.asset} ${fit.side}`,
			`At normal size the latest paper signal projects a $${fit.normal_notional_usd.toFixed(2)} order with $${fit.normal_stress_risk_usd.toFixed(2)} stressed loss. Actual losses can be higher.`,
			...entry.notes,
		] : entry.notes}
		{busy}
		errorMessage={actionError}
		on:cancel={closeDialog}
		on:confirm={(event) => run(
			() => startProbation(strategyId, { confirm: event.detail.phrase }, status ?? undefined, fit),
			() => (dialog = null),
		)}
	/>
{:else if dialog === 'graduate' && (permits.graduate || canSettle)}
	<TypedConfirmDialog
		title="Graduate to full size?"
		phrase={GO_LIVE_CONFIRM_PHRASE}
		confirmLabel="Graduate"
		danger
		message={sharedPoolLive
			? `Confirm the first live execution check for ${strategyId}. Verified settlement allows real-money orders at normal pool size.`
			: `Probation ends and ${strategyId} will trade with real money at 100% of normal size.`}
		{busy}
		errorMessage={actionError}
		on:cancel={closeDialog}
		on:confirm={(event) => run(
			() => graduateProbation(strategyId, { confirm: event.detail.phrase }),
			() => (dialog = null),
		)}
	/>
{:else if dialog === 'demote'}
	<TypedConfirmDialog
		title="Demote to paper?"
		phrase="DEMOTE"
		confirmLabel="Demote"
		message={`Stop new live entries for ${strategyId}. An open live trade runs to its stop or exit, then the strategy moves back to paper.`}
		askReason
		{busy}
		errorMessage={actionError}
		on:cancel={closeDialog}
		on:confirm={(event) => run(() => demoteProbation(strategyId, event.detail.reason), () => (dialog = null))}
	/>
{/if}
