<script lang="ts">
	export let name: 'logo' | 'right' | 'back' | 'down' | 'arrow' | 'rise' | 'fall' | 'pause' | 'play' | 'power' | 'shield' | 'filter' | 'close' | 'reset' | 'clock' | 'blocked' | 'check' | 'info' | 'pulse' | 'bars';
	export let size = 16;
</script>

<svg width={size} height={size} class="shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
	{#if name === 'logo'}
		<path fill="currentColor" stroke="none" d="M1 3h23l-4 5H5zm5 7h13l-4 5H6zm0 7h8l-4 5H6z"/>
	{:else if name === 'right'}
		<path d="m9 6 6 6-6 6"/>
	{:else if name === 'back'}
		<path d="m10 5-7 7 7 7M4 12h17"/>
	{:else if name === 'down'}
		<path d="m6 9 6 6 6-6"/>
	{:else if name === 'arrow'}
		<path d="M5 12h14m-6-6 6 6-6 6"/>
	{:else if name === 'rise'}
		<path d="M5 19 19 5M6 5h13v13"/>
	{:else if name === 'fall'}
		<path d="M5 5l14 14M6 19h13V6"/>
	{:else if name === 'pause'}
		<path stroke-width="3" d="M8 5v14m8-14v14"/>
	{:else if name === 'play'}
		<path d="M6 4v16l14-8z"/>
	{:else if name === 'power'}
		<path d="M12 2v10M6 5a9 9 0 1 0 12 0"/>
	{:else if name === 'shield'}
		<path d="m12 2 8 3v6q0 7-8 11-8-4-8-11V5zm-4 9 3 3 5-5"/>
	{:else if name === 'filter'}
		<path d="M3 7h4m4 0h10M3 17h10m4 0h4"/><circle cx="9" cy="7" r="2"/><circle cx="15" cy="17" r="2"/>
	{:else if name === 'close'}
		<path d="m6 6 12 12M18 6 6 18"/>
	{:else if name === 'reset'}
		<path d="M3 4v6h6M3 10a9 9 0 1 1 1 7"/>
	{:else if name === 'clock'}
		<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>
	{:else if name === 'blocked'}
		<circle cx="12" cy="12" r="9"/><path d="M6 6l12 12"/>
	{:else if name === 'check'}
		<path d="m4 12 5 5L20 6"/>
	{:else if name === 'info'}
		<circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.1"/>
	{:else if name === 'pulse'}
		<path d="M2 12h5l3-8 4 16 3-8h5"/>
	{:else if name === 'bars'}
		<path d="M4 20v-3m5 3v-8m5 8V7m5 13V3" stroke-width="3"/>
	{/if}
</svg>
