<script lang="ts">
	import type { ProprMirror, ProprOverview } from '$lib/api/propr';
	import { fmtUsd, fmtWhen, measured, signedUsd, timestamp, toneOf } from './format';

	export let mirror: ProprMirror | null;
	export let overview: ProprOverview | null;
	export let venueStale: boolean;
	export let mirrorStale: boolean;
	export let checked: number;
	export let now: number;

	$: halt = overview?.limits ?? mirror?.halt;
	$: slice = overview?.capital_slice ?? mirror?.capital_slice;
	$: venueEquity = overview?.status?.account_value;
	$: useVenue = measured(venueEquity) && !venueStale;
	$: equity = useVenue ? venueEquity : halt?.equity;
	$: daily = measured(halt?.equity) && measured(halt?.day_start_equity)
		? halt.equity - halt.day_start_equity : null;
	// Use both operands from one mirror check. An earlier challenge can outlive a key change.
	$: net = measured(halt?.equity) && measured(halt?.starting_balance) ? halt.equity - halt.starting_balance : null;
	$: previous = (halt?.preview ? venueStale : mirrorStale) || !Number.isFinite(timestamp(halt?.checked_at)) || now - timestamp(halt?.checked_at) > 180_000;
	$: limits = [
		{ title: 'Daily loss', value: halt?.daily_loss, cap: halt?.daily_loss_limit_usd,
			line: halt?.daily_halt_at_usd, note: 'Pause', goal: false },
		{ title: 'Drawdown', value: halt?.drawdown_used, cap: halt?.drawdown_allowance_usd,
			line: halt?.drawdown_recovery_at_usd, stop: halt?.drawdown_hard_stop_at_usd, note: 'Recovery', goal: false },
		{ title: 'Profit target', value: halt?.profit_progress_usd, cap: halt?.profit_target_usd,
			line: null, note: 'Remaining', goal: true }
	];

	function percentage(value: number | null | undefined, cap: number | null | undefined) {
		if (!measured(value) || !measured(cap) || cap <= 0) return null;
		return Math.min(100, Math.max(0, value / cap * 100));
	}
</script>

<section class="terminal-card min-w-0 overflow-hidden" aria-label="Challenge summary">
	<div class="grid min-w-0 grid-cols-2 items-stretch gap-px bg-sc-line lg:grid-cols-[1.25fr_1fr_1fr_1fr]">
		<div class="bg-sc-panel p-3 sm:p-4">
			<div class="label">Challenge equity</div>
			<div class="mt-1 text-xl font-semibold tabular-nums text-sc-ink sm:text-2xl">{fmtUsd(equity)}</div>
			<div class="mt-1 text-xs text-sc-ink3">
				{#if useVenue}Venue · {fmtWhen(checked)}
				{:else if measured(halt?.equity)}Mirror reading · {fmtWhen(halt?.checked_at)}
				{:else}Awaiting account data{/if}
			</div>
		</div>
		<div class="bg-sc-panel p-3 sm:p-4">
			<div class="label">Challenge change</div>
			<div class={'mt-1 text-xl font-semibold tabular-nums sm:text-2xl ' + toneOf(net)}>{signedUsd(net)}</div>
			<div class="mt-1 text-xs text-sc-ink3">{measured(halt?.starting_balance) ? 'From ' + fmtUsd(halt?.starting_balance) : 'Start balance unavailable'}</div>
		</div>
		<div class="bg-sc-panel p-3 sm:p-4">
			<div class="label">{halt?.daily_rule_fully_enforced === false ? 'Since first reading' : halt?.day === new Date(now).toISOString().slice(0, 10) ? 'Today · UTC' : 'Daily change · UTC'}</div>
			<div class={'mt-1 text-xl font-semibold tabular-nums sm:text-2xl ' + toneOf(daily)}>{signedUsd(daily)}</div>
			<div class="mt-1 text-xs text-sc-ink3">{halt?.preview && !measured(daily) ? 'No daily reading yet' : halt?.day ? 'Mirror · ' + halt.day : 'Mirror day change'}</div>
		</div>
		<div class="bg-sc-panel p-3 sm:p-4">
			<div class="label">Base risk per trade</div>
			<div class="mt-1 text-xl font-semibold tabular-nums text-sc-ink sm:text-2xl">{fmtUsd(slice?.risk_usd_per_trade)}</div>
			<div class="mt-1 text-xs text-sc-ink3">{measured(slice?.risk_pct) && measured(slice?.slice_usd)
				? slice.risk_pct + '% of ' + fmtUsd(slice.slice_usd) + ' per strategy'
				: mirror?.risk_pct && !Object.keys(mirror.strategies).length ? mirror.risk_pct + '% · Select strategies to size trades' : 'Awaiting position size'}</div>
		</div>
	</div>
	{#if halt?.checked_at}
		<div class="border-t border-sc-line bg-sc-panel px-3 py-3 sm:px-4">
			<div class="mb-3 flex flex-wrap items-center justify-between gap-1">
				<h2 class="text-sm font-semibold text-sc-ink">Challenge limits</h2>
				<span class="text-xs text-sc-ink3" class:text-amber-400={previous}>{halt.preview ? previous ? 'Last limit preview' : 'Venue preview' : previous ? 'Last known mirror limits' : 'Mirror check'} · {fmtWhen(halt.checked_at)}</span>
			</div>
			<div class="grid min-w-0 gap-4 md:grid-cols-3 md:gap-7">
				{#each limits as item}
					{@const fill = percentage(item.value, item.cap)}
					{@const line = percentage(item.line, item.cap)}
					{@const stop = percentage(item.stop, item.cap)}
					{@const tripped = fill !== null && line !== null && fill >= line}
					<div class="min-w-0 space-y-1.5">
						<div class="flex flex-wrap items-center justify-between gap-1 text-xs text-sc-ink2">
							<span>{item.title}</span>
							<span class="font-plex-mono tabular-nums">{fmtUsd(item.value)} / {fmtUsd(item.cap)}</span>
						</div>
						<div class="relative h-1.5 rounded-full bg-sc-raise" aria-hidden="true">
							{#if fill !== null}
								<span class={'absolute inset-y-0 left-0 rounded-full ' + (item.goal ? 'bg-emerald-400' : tripped ? 'bg-red-400' : fill >= 50 ? 'bg-amber-400' : 'bg-sc-accent')} style:width={fill + '%'}></span>
							{/if}
							{#if line !== null}<span class="absolute -inset-y-0.5 w-px bg-sc-ink" style:left={line + '%'}></span>{/if}
							{#if stop !== null}<span class="absolute -inset-y-0.5 w-px bg-red-400" style:left={stop + '%'}></span>{/if}
						</div>
						<div class="text-xs text-sc-ink3">
							{#if item.goal && measured(item.cap) && measured(item.value)}
								{item.value >= item.cap ? 'Target reached' : fmtUsd(item.cap - item.value) + ' remaining'}
							{:else if !item.goal && measured(item.line)}
								{item.note} at {fmtUsd(item.line)}{#if measured(item.stop)} · Stop at {fmtUsd(item.stop)}{/if}
							{:else}Limit unavailable{/if}
						</div>
					</div>
				{/each}
			</div>
			{#if halt.preview && !measured(halt.daily_loss)}
				<p class="mt-3 text-xs text-sc-ink3">The mirror has no opening balance for this day. Check daily loss at Propr before enabling new entries.</p>
			{/if}
			<details class="mt-3 text-xs text-sc-ink3">
				<summary class="cursor-pointer hover:text-sc-ink">Challenge rules and safeguards</summary>
				<div class="mt-2 grid gap-2 leading-relaxed">
					<p>{halt.rules_source === 'challenge' ? 'Using the rules on this challenge.' : 'Using fallback limits because the challenge rules were unavailable.'}
						Daily loss resets at midnight UTC. Drawdown is {halt.drawdown_type === 'trailing' ? 'measured from the highest balance' : halt.drawdown_type === 'static' ? 'measured from the starting balance' : 'shown against the last reported allowance'}.
						Recovery reduces position size. At the hard stop the mirror blocks new entries. Closing remains subject to venue availability.</p>
					{#if slice?.roster_size}
						<p>The base risk is shown before recovery and current exposure adjustments. The mirror divides the challenge balance across {slice.roster_size} strategies. Each entry needs a stop. The risk calculation accounts for existing positions.</p>
					{/if}
					{#if overview?.errors?.attempts}
						<p>Challenge attempts are unavailable. Refresh the venue to retry.</p>
					{:else if overview?.attempts?.length}
						<details>
							<summary class="cursor-pointer">Challenge attempts ({overview.attempts.length})</summary>
							<div class="mt-2 max-h-48 overflow-auto">
								{#each overview.attempts as attempt}
									<div class="flex flex-wrap justify-between gap-2 border-t border-sc-line py-1.5">
										<span>{String(attempt.id ?? attempt.attemptId ?? '—')}</span>
										<span>{String(attempt.status ?? '—')}</span>
										<span>{fmtWhen(attempt.createdAt ?? attempt.created_at)}</span>
									</div>
								{/each}
							</div>
						</details>
					{/if}
				</div>
			</details>
		</div>
	{/if}
</section>

<style lang="postcss">
	.label { @apply font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3; }
</style>
