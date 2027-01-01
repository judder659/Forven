<script lang="ts">
	import { pilot } from '$lib/stores/pilot';
	import PilotPanel from '$lib/components/portfolio/PilotPanel.svelte';
	import TradingDesk from '$lib/components/trading/desk/TradingDesk.svelte';
</script>

<svelte:head>
	<title>Live Trades | Forven</title>
	<meta name="description" content="Exchange trading desk: positions, orders, funding and open interest, refusals and results against the backtest. Check the verified network before reviewing an order." />
</svelte:head>

{#if $pilot.mode==='slots' || $pilot.mode==='compare'}
	<TradingDesk mode="live" />
{:else if $pilot.mode==='pool' && $pilot.localNetwork}
	{#key $pilot.localNetwork}
		<TradingDesk mode="live" observerNetwork={$pilot.localNetwork} />
	{/key}
{:else}
	<div class="h-full min-h-0 overflow-y-auto p-[clamp(12px,1.65vw,26px)]">
		<div class="mx-auto grid max-w-[1440px] gap-4">
			<h1 class="text-[21px] sm:text-[24px] tracking-tight font-semibold text-sc-ink">Live trades</h1>
			<PilotPanel desk />
		</div>
	</div>
{/if}
