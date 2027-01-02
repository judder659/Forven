<script lang="ts">
	export let kind: 'trades' | 'backtests';
	export let loading: boolean;
	export let error: string;
	export let filtered: boolean;
	export let retry: () => void;
	export let clear: () => void;
</script>

<div class="m-4 flex min-w-0 flex-wrap items-center gap-3 rounded-lg border border-sc-line bg-sc-panel p-4 text-sm text-sc-ink2 [overflow-wrap:anywhere]">
	{#if loading}
		<p role="status">Loading {kind}…</p>
	{:else if error}
		<p role="alert" class="text-amber-300">{error}</p>
		<button type="button" class="terminal-button" on:click={retry}>Retry</button>
	{:else if filtered}
		<p role="status">No {kind} match these filters.</p>
		<button type="button" class="terminal-button" on:click={clear}>Clear filters</button>
	{:else if kind === 'trades'}
		<p role="status">No trades recorded yet. Simulated trades appear here once a paper strategy opens a position.</p>
		<a class="terminal-button" href="/paper-trades">Open Paper Trades</a>
	{:else}
		<p role="status">No backtests yet. Completed runs will appear here.</p>
		<a class="terminal-button" href="/backtest/new?example=1">Try an example</a>
	{/if}
</div>
