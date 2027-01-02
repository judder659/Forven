<script lang="ts">
	import { pilot } from '$lib/stores/pilot';
	import ExchangeAccount from './ExchangeAccount.svelte';
	import EngineReviewLink from '$lib/components/lifecycle/EngineReviewLink.svelte';
	import { stamp, units, usd, price, width } from './display';
	import { explain, dollars, fraction, position, posture, stages, protection, nextAction, urgent } from './pilotDisplay';

	export let desk = false;
	export let view: 'all' | 'overview' | 'exposure' | 'safeguards' | 'activity' = 'all';
	export let asset = '';
	export let network: string | null | undefined = null;
	let search = '';
	let filter: 'all' | 'open' | 'held' = 'all';
	let rows = 12;
	const eventNames={
		fill:'Exchange fill',forced:'Forced reduction',funding:'Funding',fee:'Fee',
		adjustment:'Ledger adjustment',suspense:'Unassigned change',residual:'Residual'
	};
	const checks=[
		['pool_stress','Loss under stress'],['margin','Margin reserved'],
		['daily_room','Daily loss budget'],['drawdown_room','Drawdown budget']
	];
	$: v = $pilot.view;
	$: mismatch = !!(v && network && network!=='unknown' && v.network!==network);
	$: alerts = v ? [...new Set([v.incident,...v.blockers].filter((s):s is string=>!!s))] : [];
	$: due = new Set(v?.legs.filter(l=>l.due_ms).map(l=>l.strategy));
	$: active = new Set(v?.legs.map(l=>l.strategy));
	$: choices = new Map(v?.choices.map(d=>[d.strategy,d]));
	$: filtered = (v?.roster ?? []).filter(s=>
		(!asset || s.asset === asset) && [s.strategy,s.asset].join(' ').toLowerCase().includes(search.trim().toLowerCase()) &&
		(filter==='open' ? active.has(s.strategy) : filter==='held' ? s.holds.length || due.has(s.strategy) ||
		(choices.has(s.strategy) && choices.get(s.strategy)?.decision!=='accepted') : true));
	$: paused = !!v && (v.state!=='running' || !v.active || alerts.length>0 || v.pending || v.due_count>0);
</script>

<section aria-label="Execution monitor" data-testid="pilot-monitor"
	class="grid min-w-0 content-start gap-4 rounded-md border border-sc-line bg-sc-panel p-3 text-[13px] leading-5 text-sc-ink2 [overflow-wrap:anywhere] md:p-5">
	{#if !v && $pilot.localNetwork && (!network || network==='unknown' || network===$pilot.localNetwork)}
		{#key $pilot.localNetwork}
			<ExchangeAccount network={$pilot.localNetwork} {desk} riskSection={view} {asset} />
		{/key}
	{:else if !v || mismatch}
		<div class="flex min-w-0 flex-wrap items-center justify-between gap-2">
			<div>
				<h2 class="text-base font-semibold text-sc-ink">Shared capital · {#if $pilot.mode==='checking'}Checking status{:else}Status unknown{/if}</h2>
				<p role="status" class="text-amber-300">{explain(mismatch?'display_scope_mismatch':$pilot.reason||'status_unverified')}</p>
			</div>
			<button type="button" class="terminal-button min-h-10 px-3" on:click={pilot.refresh}>Check again</button>
		</div>
		{#if $pilot.mode!=='checking'}
			<p>Live balances and positions are hidden. An unavailable report does not mean the account is flat or trading has stopped.</p>
		{/if}
	{:else}
		<header class="flex flex-wrap items-center justify-between gap-3">
			<div>
				<div class="flex flex-wrap items-center gap-2">
					<h2 class="text-lg font-semibold text-sc-ink">Shared capital</h2>
					<span class="rounded border border-sc-line2 px-2 py-0.5 text-xs font-medium {v.network==='mainnet'?'text-orange-300':'text-sc-accent'}">
						{v.network==='mainnet'?'Mainnet · real money':'Testnet · test funds'}
					</span>
					<span class="font-medium {urgent(v)?'text-red-300':paused?'text-amber-300':'text-emerald-300'}">
						{posture[v.state]}{v.state==='running' && paused?' · entry checks pending':''}
					</span>
				</div>
				<p class="mt-1 text-xs">Hyperliquid · Account <span class="font-mono">{v.account_tag}</span> · Signed report {stamp(v.at_ms)}</p>
			</div>
			<div class="flex flex-wrap items-center gap-x-4">
				<EngineReviewLink />
				<a class="inline-flex min-h-10 items-center text-sc-accent hover:underline" href={desk?'/risk?scope=live&portfolio=pool#portfolio':'/live-trades'}>
					{desk?'Review portfolio risk':'Live trades'} →
				</a>
			</div>
		</header>
		{#if alerts.length}
			<div class="grid gap-1 rounded border px-3 py-2 {urgent(v)?'border-red-800 bg-red-950/20 text-red-200':'border-amber-800 bg-amber-950/20 text-amber-200'}" role={urgent(v)?'alert':'status'}>
				{#each alerts.slice(0,3) as code}<p>{explain(code)}</p>{/each}
				{#if alerts.length>3}
					<details><summary class="cursor-pointer underline">{alerts.length-3} more checks</summary>
						{#each alerts.slice(3) as code}<p>{explain(code)}</p>{/each}
					</details>
				{/if}
			</div>
		{/if}
		<div class="grid grid-cols-2 gap-x-3 gap-y-4 border-y border-sc-line py-3 tabular-nums sm:grid-cols-4">
			<div>Equity<strong class="block text-lg text-sc-ink">{usd(v.equity)}</strong></div>
			<div>Available collateral<strong class="block text-lg text-sc-ink">{usd(v.available)}</strong></div>
			<div>Strategy positions<strong class="block text-lg text-sc-ink">{v.legs.length}<span class="ml-1.5 text-xs font-normal text-sc-ink2">across {v.roster.length} strategies</span></strong></div>
			<div>Pending exits<strong class="block text-lg {v.due_count?'text-amber-300':'text-sc-ink'}">{v.due_count}</strong></div>
		</div>

		{#if view === 'all' || view === 'safeguards'}
		<section aria-label="Account risk" class="grid min-w-0 gap-3">
			<div class="flex flex-wrap items-baseline justify-between gap-x-4">
				<h3 class="text-base font-semibold text-sc-ink">Risk against limits</h3>
				<span>Approved stress cap {usd(v.max_loss)} · Up to {fraction(v.max_stress)} of equity</span>
			</div>
			<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
				{#each checks as [name,title]}
					{@const item=v.checks.find(c=>c.name===name)}
					{@const limit=item && (name==='pool_stress'?Math.min(Number(item.limit),Number(v.max_loss)):Number(item.limit))}
					{@const high=item && (Number(item.used)>=Number(limit))}
					<div>
						<div>{title}</div>
						{#if item && limit!==undefined}
							<p class="mb-2 mt-1 tabular-nums"><strong class={high?'text-red-300':'text-sc-ink'}>{usd(item.used)}</strong> / {usd(limit)}</p>
							<div aria-hidden="true" class="h-1.5 overflow-hidden rounded-sm bg-sc-line2">
								<div class="h-full {high?'bg-red-400':'bg-sc-accent'}" style:width={width(item.used,limit)}></div>
							</div>
						{:else}<p class="text-amber-300">Unverified</p>{/if}
					</div>
				{/each}
			</div>
			<p class="text-xs">Daily and drawdown bars compare the projected loss with the remaining budget. Account read {stamp(v.observation_ms)}{v.observation_kind==='recovery'?' · Recovery read. New exposure requires a full check.':''}</p>
		</section>

		{/if}
		{#if view === 'all' || view === 'exposure'}
			{#if asset}
				<a class="text-sc-accent" href="/risk?scope=live&section=exposure">Showing {asset} · View all assets →</a>
			{/if}
		{#each v.markets.filter(m => !asset || m.asset === asset) as c}
			{@const gross=Number(c.long)+Number(c.short)}
			{@const flat=c.venue!==null && !Number(c.venue)}
			<section class="grid min-w-0 gap-3 rounded-md border border-sc-line2 bg-sc-panel2 p-3" aria-label={c.asset+' net exposure'}>
				<header class="flex flex-wrap items-baseline justify-between gap-x-4">
					<h3 class="text-base font-semibold text-sc-ink">{c.asset} · Exchange net {position(c.venue)}</h3>
					<p>Mark {price(c.mark)} · {c.leverage?units(c.leverage)+'× cross margin':'Leverage unverified'}</p>
				</header>
				<div>
					<div class="flex justify-between gap-2 tabular-nums">
						<span class="text-emerald-300">Long {units(c.long)} {c.asset}</span><span class="text-orange-300">Short {units(c.short)} {c.asset}</span>
					</div>
					<div class="mt-1.5 flex h-2 overflow-hidden rounded-sm bg-sc-line2" aria-hidden="true">
						<div class="bg-emerald-400" style:width={width(c.long,gross)}></div>
						<div class="bg-orange-400" style:width={width(c.short,gross)}></div>
					</div>
				</div>
				{#if Number(c.long)>0 && Number(c.short)>0}
					<p class="text-sc-ink">{flat?'Both strategies still have open risk. ':''}If all longs exit first, the target becomes {position(c.after_long_exit)} {c.asset}. If all shorts exit first, it becomes {position(c.after_short_exit)} {c.asset}. Any increase needs fresh authorization and protection.</p>
				{/if}
				<div class="flex flex-wrap items-baseline justify-between gap-2 text-xs">
					<span class={c.covered && c.deadline_ms===null?'text-sc-ink':'text-red-300'}>{protection(c)}{c.deadline_ms?' · Due '+stamp(c.deadline_ms):c.confirmation_ms?' · Checked '+stamp(c.confirmation_ms):''}</span>
					<span>Exit margin {usd(c.margin)} · Stress {usd(c.stress)}</span>
				</div>
			</section>
		{/each}
		<section class="grid min-w-0 gap-2" aria-label="Strategy decisions">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h3 class="text-base font-semibold text-sc-ink">Strategy decisions</h3>
				<div class="flex flex-wrap gap-2">
					<input type="search" aria-label="Find strategy" class="min-h-10 min-w-0 max-w-full rounded border border-sc-line2 bg-sc-bg px-3 text-sc-ink" placeholder="Find strategy or asset" bind:value={search} />
					<select aria-label="Position filter" class="min-h-10 rounded border border-sc-line2 bg-sc-bg px-3 text-sc-ink" bind:value={filter}>
						<option value="all">All strategies</option>
						<option value="open">Open positions</option>
						<option value="held">Needs review</option>
					</select>
				</div>
			</div>
			{#each filtered.slice(0,rows) as s (s.strategy)}
				{@const d=choices.get(s.strategy)}
				{@const legs=v.legs.filter(l=>l.strategy===s.strategy)}
				<article class="grid min-w-0 gap-2 border-t border-sc-line py-2">
					<header class="flex flex-wrap items-baseline justify-between gap-1.5">
						<h4 class="font-semibold text-sc-ink">{s.strategy} · {s.asset}</h4>
						<span>{stages[s.stage]}{s.stage==='trial' && s.tier?' · '+fraction(s.tier):''} · {s.credited} / {s.required} verified cycles</span>
					</header>
					{#each legs as leg}
						<div class="grid grid-cols-2 gap-2 rounded bg-sc-panel2 px-3 py-2 tabular-nums sm:grid-cols-3 lg:grid-cols-6">
							<div>Strategy size<strong class="block {leg.side==='long'?'text-emerald-300':'text-orange-300'}">{leg.side==='long'?'Long':'Short'} {units(leg.units)} {leg.asset}</strong></div>
							<div>Entry<span class="block text-sc-ink">{price(leg.entry)}</span></div>
							<div>Strategy stop<span class="block text-sc-ink">{price(leg.stop)}</span></div>
							<div>Target<span class="block text-sc-ink">{leg.target?price(leg.target):'None'}</span></div>
							<div>Tested leverage<span class="block text-sc-ink">{leg.leverage?units(leg.leverage)+'×':'Unknown'}</span></div>
							<div>Net P&amp;L<strong class="block {Number(leg.net)<0?'text-orange-300':'text-sc-ink'}">{usd(leg.net)}</strong></div>
						</div>
						<p class="text-xs tabular-nums">Fees {dollars(leg.fees)} · Funding {dollars(leg.funding)}{v.outstanding_funding ? ' · Settlement incomplete' : ''}</p>
						{#if leg.due_ms}<p class="text-amber-300">Exit pending since {stamp(leg.due_ms)}. This position is still open.</p>{/if}
					{/each}
					{#if s.holds.length}<p class="text-amber-300">{s.holds.map(explain).join(' · ')}</p>{/if}
					{#if s.consent_until_ms}
						<p>One-cycle consent {s.consent_used?'used':'expires '+stamp(s.consent_until_ms)}.</p>
					{/if}
					{#if d}
						{#if d.decision!=='accepted' || !legs.length}
							<p class={d.decision==='accepted'?'':'text-amber-200'}>{nextAction(d,s)}</p>
						{/if}
						<details open={s.reviewed && !s.consent_used}>
							<summary class="cursor-pointer py-1 text-sc-accent">Last {d.side} decision · {stamp(d.at_ms)} · {d.requested?'Requested '+usd(d.requested):'Normal size '+usd(d.normal)}</summary>
							<div class="mt-1 grid min-w-0 gap-1 rounded border border-sc-line2 p-3 tabular-nums sm:grid-cols-2">
								<span>Requested size {d.requested?usd(d.requested):'No order'} · Normal {usd(d.normal)}</span>
								<span>Quantity {units(d.units)} {s.asset} · Stop {price(d.stop)}</span>
								<span>Minimum entry {usd(d.minimum)}</span>
								<span>Exit value {usd(d.exit_value)} · Minimum {usd(d.min_exit)}</span>
								<span>Initial risk {usd(d.initial)} · Estimated costs {usd(d.costs)}</span>
								<span>Forward risk {usd(d.forward)} · Stress loss {usd(d.loss)}</span>
								{#if s.reviewed}<p class="sm:col-span-2">Approval requires the separate operator console. It can apply only to a future signal within these limits.</p>{/if}
							</div>
						</details>
					{:else if !legs.length && !s.holds.length}
						<p>No decision in the latest scan.</p>
					{/if}
				</article>
			{:else}
				<p class="py-3">No strategy matches this filter.</p>
			{/each}
			{#if rows<filtered.length}
				<button type="button" class="terminal-button min-h-10" on:click={()=>rows+=12}>Show more · {filtered.length-rows} remaining</button>
			{/if}
		</section>

		{/if}
		{#if view === 'all' || view === 'activity'}
		<section class="grid min-w-0 gap-2 border-t border-sc-line pt-3" aria-label="Recent account activity">
			<h3 class="text-base font-semibold text-sc-ink">Recent fills and funding</h3>
			{#each v.activity as a}
				<div class="grid min-w-0 gap-1 border-b border-sc-line py-2 tabular-nums sm:grid-cols-2 lg:grid-cols-4">
					<span>{stamp(a.at_ms)}</span>
					<strong class="text-sc-ink">{eventNames[a.kind]} · {a.asset}</strong>
					<span>{a.strategies.join(', ') || 'Unassigned'}</span>
					{#if a.kind==='funding'}<span>Wallet {dollars(a.funding)}</span>
					{:else if a.kind==='adjustment'}<span>Zero net change at {price(a.price)}</span>
					{:else if a.kind==='fee'}<span>Cost {dollars(a.charges)}</span>
					{:else if a.kind==='suspense'}<span class="text-red-300">Attribution pending</span>
					{:else}<span>{Number(a.units)>0?'Buy':'Sell'} {units(a.units.replace(/^-/,' '))} at {price(a.price)} · Fee {dollars(a.charges)}</span>{/if}
					{#if a.allocations.length>1}
						<details class="sm:col-span-2 lg:col-span-4">
							<summary class="cursor-pointer py-1 text-sc-accent">Strategy breakdown</summary>
							{#each a.allocations as p}
								<p>{p.strategy} · {#if a.kind==='funding'}Funding {dollars(p.funding)}{:else}{p.units} {a.asset} · Fee {dollars(p.charges)}{/if}</p>
							{/each}
						</details>
					{/if}
				</div>
			{:else}
				<p>No activity has been recorded in this ledger.</p>
			{/each}
		</section>

		{/if}
		{#if view === 'all' || view === 'safeguards'}
		<details class="border-t border-sc-line pt-2">
			<summary class="cursor-pointer py-2 text-sc-ink">Safety checks and approval · {v.connected?'Feed reconciled':'Feed unconfirmed'}</summary>
			<div class="grid gap-2 text-xs sm:grid-cols-2">
				<span>Last market update {stamp(v.feed_ms)} · {v.gaps} feed gaps</span>
				<span>Account controls {stamp(v.controls_ms)}</span>
				<span>Independent watchdog · {v.blockers.includes('watchdog_required')?'No current confirmation':'Confirmed until '+stamp(v.watch_until_ms)}</span>
				<span>Unverified funding periods · {v.outstanding_funding}</span>
				<span>Exclusive signer lease until {stamp(v.lease_until_ms)}</span>
				<span>Remaining local API weight {v.request_room}</span>
				<span>Entry window {stamp(v.effective_ms)} to {stamp(v.expires_ms)}</span>
				<span>Protection authority until {stamp(v.protect_until_ms)}</span>
				<span>Approved study · {v.days} days · {v.eligible_signals} distinct eligible signals</span>
				<span>Release {v.release_tag} · {v.active?'Armed':'Awaiting activation'}</span>
				{#if v.last_result}<span>Last operator result · {explain(v.last_result)}</span>{/if}
			</div>
		</details>

		{/if}
		<footer class="text-xs">Read-only monitor. Use the independent operator console for approvals and recovery. A running engine checks each order again before submission.</footer>
	{/if}
</section>
