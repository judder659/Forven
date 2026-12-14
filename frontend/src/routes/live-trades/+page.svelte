<script lang="ts">
	import TradingDesk from '$lib/components/trading/desk/TradingDesk.svelte';
</script>

<svelte:head>
	<title>Live Trades | Forven</title>
	<meta name="description" content="Exchange trading desk: positions, orders, funding and open interest, refusals and results against the backtest. Check the verified network before reviewing an order." />
</svelte:head>

<TradingDesk mode="live" />
