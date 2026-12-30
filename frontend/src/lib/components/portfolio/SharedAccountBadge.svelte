<script lang="ts">
	import { pilot } from '$lib/stores/pilot';
	import { posture, urgent } from './pilotDisplay';
</script>

<a href="/live-trades" class="inline-flex min-h-7 items-center rounded-md border border-sc-line2 px-2 text-xs font-semibold hover:underline {$pilot.localNetwork ? 'text-sc-ink2' : !$pilot.view || urgent($pilot.view) || $pilot.view.network==='mainnet'?'text-red-300':'text-sc-accent'}">
	{#if $pilot.view}
		{$pilot.view.network==='mainnet'?'Mainnet':'Testnet'} · {posture[$pilot.view.state]} · {$pilot.view.legs.length} open strategy {$pilot.view.legs.length === 1 ? 'position' : 'positions'}{urgent($pilot.view)?' · review':''}
	{:else if $pilot.localNetwork}
		{$pilot.localNetwork === 'mainnet' ? 'Mainnet' : 'Testnet'} · Read only
	{:else}
		Execution status unknown
	{/if}
</a>
