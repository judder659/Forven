<script lang="ts">
	export let asset: string;
	export let size = 27;
</script>

<svg width={size} height={size} class="shrink-0" viewBox="0 0 32 32" aria-hidden="true">
	{#if asset === 'BTC'}
		<circle cx="16" cy="16" r="16" fill="#f7931a"/><path fill="white" d="M23.2 13.4c.32-2.13-1.3-3.28-3.5-4.04l.71-2.87-1.75-.44-.7 2.8-1.42-.33.7-2.82-1.75-.44-.72 2.87-3.52-.88-.47 1.87s1.3.3 1.27.32c.72.18.85.65.82 1.02l-1.99 7.98c-.09.24-.31.58-.82.45l-1.27-.32-.87 2 3.53.89-.72 2.9 1.75.44.72-2.87 1.4.36-.7 2.86 1.75.44.72-2.9c3 .57 5.26.34 6.2-2.38.77-2.19-.03-3.46-1.61-4.28 1.16-.27 2.04-1.05 2.27-2.63zm-4 5.6c-.54 2.19-4.2 1.01-5.4.71l.97-3.89c1.18.3 5 .88 4.43 3.18zm.54-5.64c-.49 1.99-3.54.98-4.53.74l.88-3.53c.99.25 4.17.71 3.65 2.79z"/>
	{:else if asset === 'ETH'}
		<circle cx="16" cy="16" r="16" fill="#657eea"/><path fill="#fff" d="M16 3 8.5 16 16 20.3 23.5 16zm0 19-7.5-4.2L16 29l7.5-11.2z"/><path fill="#26376f" opacity=".55" d="M16 3v17.3l7.5-4.3zm0 19v7l7.5-11.2z"/><path fill="#35489b" opacity=".48" d="M8.5 16 16 12.5 23.5 16 16 20.3z"/>
	{:else if asset === 'SOL'}
		<circle cx="16" cy="16" r="16" fill="#080a11" stroke="#424554"/><path fill="#47e6bc" d="M9 8h17l-3.5 4H5.5z"/><path fill="#709cfc" d="M5.5 14h17l3.5 4H9z"/><path class="fill-sc-accent" d="M9 20h17l-3.5 4H5.5z"/>
	{:else if asset === 'ARB'}
		<circle cx="16" cy="16" r="16" fill="#21456b"/><path stroke="white" stroke-width="2" fill="none" d="m16 4 11 6v12l-11 6-11-6V10z"/><path stroke="#61b8ff" stroke-width="3" d="m17 13 6 11m-8-6 4 8"/><path fill="white" d="m7 22 7-13h4l-8 15z"/>
	{:else}
		<circle cx="16" cy="16" r="15" class="fill-sc-raise stroke-sc-line2" />
		<text x="16" y="20.5" class="fill-sc-accent" font-weight="600" font-size="12" text-anchor="middle">{asset.slice(0,2)}</text>
	{/if}
</svg>
