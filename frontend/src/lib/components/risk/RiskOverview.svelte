<script lang="ts">
	import type { AccountRead } from '$lib/api/exchangeAccount';
	import { usd, width } from '$lib/components/portfolio/display';
	import RiskIcon from './RiskIcon.svelte';
	import { percent, riskLink, type distribution, type Position, type Reading, type Scope } from './overview';

	export let scope: Scope;
	export let slices: ReturnType<typeof distribution>;
	export let positions: number | undefined;
	export let readings: Reading[];
	export let caps: [string, number][] = [];
	export let signed: boolean;
	export let exchangeExposure = 'Exchange exposure unknown';
	export let unavailable: string;
	export let limitsNote: string;
	export let showLimits: boolean;
	export let exchange: AccountRead | null | undefined = undefined;
	export let positionDetails: Position[] | null = null;
	export let stopsMissing = 0;

	$: readOnly = exchange !== undefined;

	let dollars = true;
	let hovered = '';
	let expanded = '';

	$: canConvert = readings.every(item => item.basis > 0);
	$: money = dollars || !canConvert;
	$: paper = scope === 'paper';
	$: totalRisk = slices.reduce((sum, item) => sum + item.risk, 0);
	$: measure = readOnly
		? 'Share of position value at the exchange'
		: signed
			? 'Share of loss under stress'
			: paper
				? 'Share of simulated risk across strategies'
				: 'Estimated loss per coin if every stop-loss is triggered.';

	$: assetMeta = (() => {
		const map = new Map<string, { sides: Set<string>; strategies: Set<string>; size: number; missingStop: boolean; count: number }>();
		for (const p of positionDetails ?? []) {
			if (!p.asset) continue;
			let entry = map.get(p.asset);
			if (!entry) {
				entry = { sides: new Set(), strategies: new Set(), size: 0, missingStop: false, count: 0 };
				map.set(p.asset, entry);
			}
			entry.count += 1;
			if (p.side) entry.sides.add(p.side.toLowerCase());
			if (p.strategy) entry.strategies.add(p.strategy);
			if (typeof p.size === 'number' && Number.isFinite(p.size)) entry.size += p.size;
			if (!paper && !readOnly && !signed && !p.stop) entry.missingStop = true;
		}
		return map;
	})();

	$: protectedCount = positionDetails && !paper && !readOnly && !signed
		? positionDetails.filter(p => Boolean(p.stop)).length
		: null;
	$: missingStopCount = positionDetails && !paper && !readOnly && !signed
		? positionDetails.length - (protectedCount ?? 0)
		: stopsMissing;

	function toggleExplain(name: string) {
		expanded = expanded === name ? '' : name;
	}
</script>

<div class="overview" class:single={!showLimits && !readOnly}>
	{#if readOnly}
		<section class="panel" aria-label="Exchange account">
			<div class="heading">
				<h2>Exchange account</h2>
			</div>
			<p class="subtitle">Read only · Stop risk and account limits are unverified.</p>
			<dl class="my-3 grid flex-1 content-center divide-y divide-sc-line">
				{#each [['USDC balance', usd(exchange?.cash?.total)], ['Margin used', usd(exchange?.margin)], ['Open positions', positions ?? 'Unknown'], ['Open orders', exchange?.orders?.length ?? 'Unknown']] as pair}
					<div class="flex justify-between gap-2 py-2.5 text-[13px]"><dt class="text-sc-ink2">{pair[0]}</dt><dd class="font-semibold text-sc-ink">{pair[1]}</dd></div>
				{/each}
			</dl>
			<div class="foot">
				<span class="text-xs text-sc-ink3">Observed directly at exchange</span>
				<a class="more" href={riskLink(scope, 'safeguards')}>Review safeguards <RiskIcon name="arrow" size={14} /></a>
			</div>
		</section>
	{:else if showLimits}
		<section class="panel" aria-label="Account limits">
			<div class="heading">
				<h2>{signed ? 'Shared safety limits' : paper ? 'Live safety limits (reference)' : 'Safety limits'}</h2>
				{#if readings.length && canConvert}
					<div class="flex gap-0.5 rounded-lg border border-sc-line2 bg-sc-panel2 p-0.5" role="group" aria-label="Limit units">
						<button type="button" class="unit" aria-label="Dollars" aria-pressed={money} on:click={() => dollars = true}>$</button>
						<button type="button" class="unit" aria-label="Percent" aria-pressed={!money} on:click={() => dollars = false}>%</button>
					</div>
				{/if}
			</div>
			<p class="subtitle">{readings.length ? 'Click any limit to see how it protects your account.' : limitsNote}</p>

			<div class="my-2 grid flex-1 content-start gap-2">
				{#each readings as row}
					{@const ratio = row.limit > 0 ? row.used / row.limit : Infinity}
					{@const remaining = Math.max(0, row.limit - row.used)}
					{@const isOpen = expanded === row.name}
					{@const usedText = money ? usd(row.used) : percent(row.used / row.basis)}
					{@const limitText = money ? usd(row.limit) : percent(row.limit / row.basis)}
					{@const remText = money ? usd(remaining) : percent(remaining / row.basis)}
					<button
						type="button"
						class="meter-row"
						class:open={isOpen}
						aria-expanded={isOpen}
						on:click={() => toggleExplain(row.name)}
					>
						<span class="flex flex-wrap items-baseline justify-between gap-2">
							<span class="inline-flex items-center gap-1.5 text-[13px] font-semibold text-sc-ink">
								{row.name}
								<span class="chev" aria-hidden="true"><RiskIcon name="right" size={12} /></span>
							</span>
							<span class="text-xs text-sc-ink3">
								<b class={ratio >= 1 ? 'text-red-300' : ratio >= 0.75 ? 'text-amber-300' : 'text-sc-ink'}>{usedText}</b>
								/ {limitText}
							</span>
						</span>
						<span class="mt-1.5 block h-[7px] overflow-hidden rounded-full bg-sc-line">
							<span
								class="block h-full rounded-full transition-[width] duration-200 {ratio >= 1 ? 'bg-red-400' : ratio >= 0.75 ? 'bg-amber-400' : 'bg-emerald-400'}"
								style:width={row.limit > 0 ? width(row.used, row.limit) : '100%'}
							></span>
						</span>
						<span class="mt-1.5 flex items-center justify-between gap-2 text-[11px] text-sc-ink3">
							<span>{ratio >= 1 ? 'Limit reached — new live entries paused' : `${remText} room remaining`}</span>
							<span>{Number.isFinite(ratio) ? Math.round(ratio * 100) : 100}% used</span>
						</span>
						{#if isOpen}
							<span class="mt-2 block border-t border-sc-line pt-2 text-left text-xs leading-relaxed text-sc-ink2">
								{row.explanation}
								<span class="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-sc-ink3">
									<span>Used: <b class="text-sc-ink">{usd(row.used)}</b>{row.basis > 0 ? ` (${percent(row.used / row.basis)})` : ''}</span>
									<span>Limit: <b class="text-sc-ink">{usd(row.limit)}</b>{row.basis > 0 ? ` (${percent(row.limit / row.basis)})` : ''}</span>
									<span>Remaining: <b class="text-sc-ink">{usd(remaining)}</b></span>
								</span>
							</span>
						{/if}
					</button>
				{:else}
					{#if caps.length}
						<dl class="divide-y divide-sc-line">
							{#each caps as [label, cap]}
								<div class="flex justify-between gap-3 py-2.5 text-[13px]"><dt class="text-sc-ink2">{label}</dt><dd class="font-semibold text-sc-ink">{percent(cap)}</dd></div>
							{/each}
						</dl>
						<p class="mt-1 text-xs text-sc-ink3">Usage requires current equity, baselines and position risk.</p>
					{:else}
						<div class="grid justify-items-center gap-2.5 py-6 text-center text-sc-ink3">
							<RiskIcon name="offline" size={28} />
							<p class="text-xs">{unavailable || 'Risk telemetry is incomplete. Waiting for current limits and equity.'}</p>
						</div>
					{/if}
				{/each}
			</div>

			<div class="foot">
				<span class="text-xs text-sc-ink3">{paper ? 'The live kill switch only affects live exposure.' : 'Enforced automatically on every order'}</span>
				<a class="more" href={riskLink(scope, 'safeguards')}>Adjust rules <RiskIcon name="arrow" size={14} /></a>
			</div>
		</section>
	{/if}

	<section class="panel" aria-label="Risk by asset">
		<div class="heading">
			<h2>{readOnly ? 'Exchange exposure' : paper ? 'Paper risk by coin' : 'Where your risk is'}</h2>
			{#if slices.length}
				<span class="text-xs text-sc-ink3">
					{#if readOnly}
						{usd(totalRisk)} total value
					{:else if paper}
						{positions ?? slices.length} simulated {positions === 1 ? 'trade' : 'trades'}
					{:else if signed}
						Projected loss under stress · {usd(totalRisk)}
					{:else}
						{usd(totalRisk)} total at stops
					{/if}
				</span>
			{/if}
		</div>
		<p class="subtitle">{measure}</p>
		{#if signed}
			<p class="text-xs {exchangeExposure === 'Exchange exposure unknown' ? 'text-amber-300' : 'text-sc-ink2'}">{exchangeExposure}</p>
		{/if}

		<div class="my-2 flex flex-1 flex-col gap-3">
			{#if slices.length}
				<div class="flex h-3 overflow-hidden rounded-full bg-sc-panel2 gap-0.5" aria-hidden="true">
					{#each slices as item (item.asset)}
						<a
							href={riskLink(scope, 'exposure', item.asset)}
							tabindex="-1"
							class="h-full transition-opacity duration-150"
							style:width="{Math.max(item.share * 100, 1.5)}%"
							style:background={item.color}
							style:opacity={!hovered || hovered === item.asset ? 1 : 0.32}
							title="{item.asset}: {paper ? percent(item.risk) : usd(item.risk)}"
							on:mouseenter={() => hovered = item.asset}
							on:mouseleave={() => hovered = ''}
						></a>
					{/each}
				</div>

				<div class="grid max-h-72 gap-1.5 overflow-y-auto pr-0.5">
					{#each slices as item (item.asset)}
						{@const meta = assetMeta.get(item.asset)}
						{@const side = meta ? (meta.sides.size === 1 ? [...meta.sides][0] : meta.sides.size > 1 ? 'mixed' : '') : ''}
						{@const stratLabel = meta ? [...meta.strategies].slice(0, 2).join(', ') : ''}
						<a
							href={riskLink(scope, 'exposure', item.asset)}
							class="asset-row"
							class:dim={Boolean(hovered) && hovered !== item.asset}
							on:mouseenter={() => hovered = item.asset}
							on:mouseleave={() => hovered = ''}
							on:focus={() => hovered = item.asset}
							on:blur={() => hovered = ''}
						>
							<span class="size-2.5 shrink-0 rounded-[3px]" style:background={item.color}></span>
							<div class="min-w-0 flex-1">
								<div class="flex flex-wrap items-center gap-1.5">
									<span class="text-[13px] font-semibold text-sc-ink">{item.asset}</span>
									{#if side}
										<span class="rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide {side === 'short' || side === 'sell' ? 'bg-red-500/15 text-red-300' : side === 'mixed' ? 'bg-sc-raise text-sc-ink2' : 'bg-emerald-500/15 text-emerald-300'}">
											{side}
										</span>
									{/if}
									{#if meta?.missingStop}
										<span class="rounded-full border border-amber-500/40 bg-amber-500/10 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">No stop</span>
									{/if}
								</div>
								{#if meta}
									<p class="mt-0.5 truncate text-[11px] text-sc-ink3">
										{#if stratLabel}{stratLabel}{/if}
										{#if !paper && meta.size > 0}{stratLabel ? ' · ' : ''}Size {usd(meta.size)}{/if}
										{#if meta.count > 1} · {meta.count} trades{/if}
									</p>
								{/if}
							</div>
							<div class="shrink-0 text-right">
								<div class="text-[13px] font-semibold text-sc-ink">{paper ? percent(item.risk) : usd(item.risk)}</div>
								<div class="text-[11px] text-sc-ink3">{percent(item.share)} of {readOnly ? 'value' : 'risk'}</div>
							</div>
						</a>
					{/each}
				</div>
			{:else}
				<div class="my-auto grid justify-items-center gap-2.5 py-6 text-center text-sc-ink3">
					<RiskIcon name={!signed && positions === 0 ? 'pie' : 'offline'} size={28} />
					<p class="text-xs">{unavailable || (signed ? 'No stress breakdown available' : positions === 0 ? 'No open positions reported.' : 'Asset breakdown unavailable')}</p>
					{#if positions && !unavailable && !signed}<span class="text-xs">{positions} open · Check position details</span>{/if}
				</div>
			{/if}
		</div>

		<div class="foot">
			{#if !readOnly && !paper && !signed && positionDetails && positionDetails.length > 0}
				<span class="text-xs {missingStopCount > 0 ? 'text-amber-300' : 'text-emerald-300'}">
					{missingStopCount > 0
						? `⚠ ${missingStopCount} ${missingStopCount === 1 ? 'position' : 'positions'} missing a stop`
						: `✓ ${protectedCount} of ${positionDetails.length} positions have stops`}
				</span>
			{:else}
				<span class="text-xs text-sc-ink3">{positions != null ? `${positions} open ${signed ? 'strategy ' : ''}${positions === 1 ? 'position' : 'positions'}` : 'Position count unverified'}</span>
			{/if}
			<a class="more" href={riskLink(scope, 'exposure')}>View positions <RiskIcon name="arrow" size={14} /></a>
		</div>
	</section>
</div>

<style lang="postcss">
	.overview {
		display: grid;
		grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
		gap: var(--gap);
	}
	.single { grid-template-columns: minmax(0, 1fr); }
	.panel {
		@apply flex min-w-0 flex-col gap-2.5 rounded-xl border border-sc-line bg-sc-panel;
		padding: var(--space);
	}
	.heading {
		@apply flex min-h-8 flex-wrap items-center justify-between gap-2;
	}
	h2 { @apply text-[15px] font-semibold tracking-tight text-sc-ink; }
	.subtitle { @apply -mt-1 text-xs text-sc-ink3; }
	.unit { @apply min-h-6 min-w-7 rounded-md px-2 text-xs font-semibold text-sc-ink3 transition-colors hover:bg-sc-hover hover:text-sc-ink; }
	.unit[aria-pressed='true'] { @apply bg-sc-accent/15 text-sc-accent; }
	.meter-row {
		@apply block w-full rounded-lg border border-transparent bg-sc-panel2 px-3 py-2.5 text-left transition-colors hover:border-sc-line2;
	}
	.meter-row.open { @apply border-sc-line2; }
	.chev { @apply inline-flex text-sc-ink3 transition-transform duration-150; }
	.meter-row.open .chev { @apply rotate-90 text-sc-accent; }
	.asset-row {
		@apply flex items-center gap-2.5 rounded-lg border border-transparent bg-sc-panel2 px-3 py-2 transition-all duration-150 hover:border-sc-line2;
	}
	.asset-row.dim { opacity: 0.38; }
	.foot {
		@apply mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-sc-line pt-3;
	}
	.more {
		@apply inline-flex items-center gap-1.5 text-xs font-medium text-sc-accent hover:underline;
	}
	@container (max-width: 720px) {
		.overview { grid-template-columns: minmax(0, 1fr); }
	}
</style>
