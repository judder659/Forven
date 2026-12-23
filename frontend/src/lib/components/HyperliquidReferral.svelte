<script lang="ts">
	import { isInTauri, openExternal } from '$lib/external-open';

	export let testnet = false;

	const referralUrl = 'https://app.hyperliquid.xyz/join/FORVEN';

	function openReferral(event: MouseEvent): void {
		if (isInTauri()) {
			event.preventDefault();
			void openExternal(referralUrl);
		}
	}
</script>

<aside aria-label="Optional Hyperliquid referral" class="mt-3 space-y-1 rounded-md border border-sc-line bg-sc-panel px-3 py-2.5 text-xs leading-relaxed text-sc-ink2">
	<p>
		<a
			href={referralUrl}
			target="_blank"
			rel="sponsored noopener noreferrer"
			on:click={openReferral}
			class="font-medium text-sc-ink underline underline-offset-2 hover:text-emerald-300"
		>Forven’s Hyperliquid Mainnet referral <span aria-hidden="true">↗</span></a>
		<span class="ml-1 text-sc-ink3">(optional)</span>
	</p>
	{#if testnet}
		<p class="font-medium text-sc-ink">You can skip this for Testnet. The link opens Mainnet, where trades use real funds.</p>
	{/if}
	<p>
		With code <span class="font-plex-mono text-sc-ink">FORVEN</span>, you get 4% off trading fees
		on your first $25M in volume. Vaults and subaccounts are excluded.
		Forven earns a share of your trading fees if you use this referral.
	</p>
</aside>
