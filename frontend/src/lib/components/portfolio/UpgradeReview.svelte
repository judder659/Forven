<script lang="ts">
	import AdmissionHistory from './AdmissionHistory.svelte';
	import MarketInspection from './MarketInspection.svelte';
	import type { AccountMode, UpgradeRead, Venue } from '$lib/api/exchangeAccount';
	import { stamp, usd } from './display';

	export let mode:AccountMode = 'unknown';
	export let review:UpgradeRead;
	export let network:Venue;
	export let accountTag:string;
	const modeNames = {standard:'Standard', unified:'Unified', portfolio_margin:'Portfolio margin', dex_abstraction:'DEX abstraction', unknown:'Unverified'};
	const results = {meets_floor:'Meets entry floor',higher_trial:'Higher trial needed',cap_exceeded:'Above the position cap',normal_only:'Only full size met the floor',below_floor:'Below floor even at normal size',unknown:'Incomplete evidence'};
	$: passed = review.minimums.filter(x=>x.status==='meets_floor').length;
	$: missing = review.minimums.filter(x=>x.status==='unknown').length;
	$: larger = review.minimums.filter(x=>x.status==='higher_trial').length;
</script>

<section aria-label="Upgrade review" data-testid="pool-upgrade" class="grid min-w-0 gap-3 rounded-md border border-sc-line bg-sc-panel2 p-3 text-xs leading-relaxed">
	<div class="flex flex-wrap items-center gap-x-3 gap-y-1">
		<h3 class="text-sm font-semibold text-sc-ink">Existing account review</h3>
		<span class="text-sc-ink2">{modeNames[mode]} account · {review.market_count} markets</span>
		<span class="ml-auto font-medium text-amber-300">Order sender offline</span>
	</div>
	<div class="grid gap-3 lg:grid-cols-2">
		<div class="grid content-start gap-1">
			<strong class="text-sc-ink">{review.matched} of {review.strategy_count} prior admissions matched</strong>
			{#if review.matched}
				<span>Prior limits · {Object.entries(review.tier_counts).map(([pct,n]) => n+' at '+pct+'%').join(' · ')}</span>
				<p>{review.research_matched} match their original paper evidence. The engine can select the smallest approved trial that fits. Prior limits stay in effect until a signed review.</p>
				{#if review.research_reviews.length}<p class="text-amber-300">Prior research needs review · {review.research_reviews.map(x=>x.strategy).join(', ')}</p>{/if}
				<p class="text-sc-ink2">{review.closed} prior closes · {review.wallet_result_closes} tied to this wallet and the current result. These do not count as new engine fills.</p>
			{:else}
				<p>Prior records could not be verified for this wallet. New or changed strategies need the current checks.</p>
			{/if}
			{#if review.exit_reviews.length}<p class="text-amber-300">Exit rule needs support · {review.exit_reviews.join(', ')}</p>{/if}
			{#if review.reviews.length}<p class="text-amber-300">Review admission · {review.reviews.map(x=>x.strategy).join(', ')}</p>{/if}
		</div>
		<div class="grid content-start gap-1">
			<strong class="text-sc-ink">Before the new sender can trade</strong>
			{#if mode==='unknown'}<p>Verify the account mode at Hyperliquid.</p>
			{:else if review.blockers.includes('account_mode_unsupported')}<p class="text-amber-300">The installed sender cannot trade in {modeNames[mode]} mode.</p>
			{:else if mode==='unified'}<p>Verify unified USDC collateral, all exchange positions and protection for each market.</p>{/if}
			{#if review.market_count>review.market_limit}<p>The first launch covers {review.market_limit} market.{#if review.expansion_cycles} Expansion requires {review.expansion_cycles} verified trade cycles and separate approval.{/if}</p>{/if}
			{#if review.blockers.includes('exposure_unresolved')}<p class="text-amber-300">Verify outstanding exposure before switching.</p>{/if}
			<p>Engine approval requires a registered comparison with at least {review.minimum_days} full UTC days and {review.minimum_signals} signals, passing results and a signed account handoff.</p>
			<p class="text-sc-ink2">Resetting the halt cannot enable this sender.</p>
		</div>
	</div>
	{#if review.matched > 0 && review.prior_ms !== null}
		{#key network+accountTag+review.prior_ms+'-'+review.matched}
			<AdmissionHistory {network} {accountTag} prior={review.prior_ms} matched={review.matched} sizes={review.trial_review ?? []} />
		{/key}
	{/if}
	{#if review.market_count > 0}
		{#key network+accountTag+review.market_count}
			<MarketInspection {network} {accountTag} markets={review.market_count} />
		{/key}
	{/if}
	{#if review.minimums.length}
		<details class="border-t border-sc-line pt-2">
			<summary class="cursor-pointer font-medium text-sc-accent">
				{review.minimums.length} previous minimum-size refusals · {passed} fit at the previous size{larger?' · '+larger+' need a higher trial':''}{missing?' · '+missing+' unknown':''}
			</summary>
			<p class="my-2 max-w-5xl">Historical order values{review.basis_usd?' using a '+usd(review.basis_usd)+' sizing basis':''}. The highlighted size first met the entry floor within the recorded cap. Fresh prices, exit sizes, fees, portfolio capacity and approval still apply. Full size is shown for comparison only.</p>
			{#each review.minimums as item}
				<div class="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 border-t border-sc-line py-1.5 tabular-nums sm:grid-cols-[minmax(8rem,1fr)_minmax(9rem,1fr)_minmax(5rem,.7fr)_minmax(10rem,1.3fr)]">
					<span class="font-medium text-sc-ink">{item.strategy} · {item.asset}</span>
					<span>{stamp(item.at_ms)}</span>
					<span class="text-sc-ink">{item.entry_usd ? usd(item.entry_usd) : '—'}</span>
					<span class={item.status==='meets_floor'?'text-sc-ink2':'text-amber-300'}>{results[item.status]}{item.first_pct?' · '+item.first_pct+'%':''}</span>
					{#if item.levels}
						<div class="col-span-full grid grid-cols-2 gap-1 sm:grid-cols-4">
							{#each item.levels as l}
								<div class={'rounded border px-2 py-1 '+(l.pct===item.first_pct?'border-sc-accent text-sc-accent':'border-sc-line text-sc-ink2')}>
									{l.pct}% · {usd(l.entry_usd)}{!l.within_cap?' · Over cap':!l.meets_floor?' · Too small':''}
								</div>
							{/each}
						</div>
					{/if}
				</div>
			{/each}
		</details>
	{/if}
</section>
