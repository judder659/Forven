<script lang="ts">
	import TradingDesk from '$lib/components/trading/desk/TradingDesk.svelte';
</script>

<svelte:head>
	<title>Paper Trades | Forven</title>
	<meta name="description" content="Paper trading desk: simulated positions, fills, funding and open interest, refusals and results against the backtest. Simulated fills only." />
</svelte:head>

<TradingDesk mode="paper" />
