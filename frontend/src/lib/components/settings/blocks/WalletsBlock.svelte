<script lang="ts">
	import HyperliquidReferral from '$lib/components/HyperliquidReferral.svelte';
	import WalletsManager from '$lib/components/settings/WalletsManager.svelte';
	import { effectiveMainnet } from '$lib/settings/effective';

	export let settings: Record<string, unknown>;

	$: onMainnet = effectiveMainnet(settings);
</script>

<WalletsManager {onMainnet} />
{#if onMainnet && settings.mainnet_armed === true}
	<HyperliquidReferral />
{/if}
