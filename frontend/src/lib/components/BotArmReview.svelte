<script lang="ts">
	import { onMount } from 'svelte';
	import { getBotLiveGate, type BotConfig, type BotLiveGate } from '$lib/api/bot_factory';
	import { listWallets, type WalletsSnapshot } from '$lib/api/wallets';
	import { armReviewedBot, armingBlock, gatePassed, savedBotIdentity, walletRoute } from '$lib/api/botExecution';
	import { forvenDashboard } from '$lib/stores/forven';
	import { readPositionCap } from '$lib/stores/operatorReview';
	import { exchangeLabel, liveNetwork } from '$lib/utils/liveDashboard';

	export let bot: BotConfig;
	export let initialWallet = bot.live_wallet ?? '';
	export let busy = false;
	export let current: () => boolean;
	export let cancel: () => void;
	export let armed: (saved: BotConfig) => void;

	const identity = savedBotIdentity(bot);
	const network = liveNetwork($forvenDashboard);
	const account = $forvenDashboard?.account?.account_scope;
	let gate: BotLiveGate | null = null;
	let wallets: WalletsSnapshot | null = null;
	let wallet = initialWallet;
	let cap = '';
	let phrase = '';
	let loading = true;
	let error = '';
	let disposed = false;
	$: changed = identity !== savedBotIdentity(bot) || network !== liveNetwork($forvenDashboard)
		|| account !== $forvenDashboard?.account?.account_scope;
	$: route = walletRoute(wallets, wallet);
	$: block = armingBlock(bot);
	$: ready = !loading && !busy && !changed && !block && network && route && gatePassed(gate, bot.id)
		&& readPositionCap(cap) !== undefined && phrase === 'GO LIVE';

	async function load() {
		loading = true;
		error = '';
		phrase = '';
		try {
			[gate, wallets] = await Promise.all([getBotLiveGate(bot.id), listWallets(true)]);
		} catch (e) {
			error = e instanceof Error ? e.message : 'Bot checks or wallets could not be loaded.';
			gate = null;
			wallets = null;
		} finally {
			loading = false;
		}
	}

	async function submit() {
		if (!ready) return;
		const review = { bot, network, account, route, wallet, cap, phrase };
		busy = true;
		error = '';
		try {
			const result = await armReviewedBot(review, () => !disposed && current() && !changed
				&& review.cap === cap && review.wallet === wallet && phrase === review.phrase);
			if (!disposed) armed(result);
		} catch (e) {
			phrase = '';
			error = e instanceof Error ? e.message : 'Could not arm this bot. Check the saved mode.';
		} finally {
			busy = false;
		}
	}

	onMount(() => {
		void load();
		return () => { disposed = true; };
	});
</script>

<div class="space-y-3 rounded-md border border-red-900 bg-red-500/5 p-3 text-[12px] text-sc-ink2 [overflow-wrap:anywhere]">
	<h3 class="font-semibold text-red-400">Arm {bot.name} · {exchangeLabel(network)}</h3>
	<p>Starting this bot after arming sends orders to Hyperliquid. Each order must meet account risk limits and carry the saved protective stop{bot.stop_loss_pct == null ? '.' : ' (' + bot.stop_loss_pct + '%).'}</p>
	{#if loading}
		<p role="status">Checking the saved settings and wallets…</p>
	{:else if changed}
		<p role="alert">The saved bot or account changed. Cancel and review again.</p>
	{:else if gate && wallets}
		<p class="font-semibold">Live checks · {gatePassed(gate, bot.id) ? 'passed' : 'not passed yet'}</p>
		<ul class="space-y-1">
			{#each gate.checks as check}
				<li><span class={check.ok ? 'text-emerald-400' : 'text-amber-400'}>{check.ok ? '✓' : '✗'} {check.label}</span> · {check.detail}</li>
			{/each}
		</ul>
		{#if block}<p class="text-amber-400">{block}</p>{/if}
		{#if !network}<p class="text-amber-400">Check the exchange network in Settings before arming.</p>{/if}
		<fieldset disabled={busy} class="flex min-w-0 flex-wrap items-end gap-3">
			<label class="min-w-0">Wallet
				<select id="go-live-wallet" bind:value={wallet} on:change={() => phrase = ''} class="terminal-select mt-1 block w-52 max-w-full">
					<option value="">Master / shared</option>
					{#each wallets.registered as item}
						<option value={item.label}>{item.label} (isolated)</option>
					{/each}
					{#if wallet && !route}<option value={wallet}>{wallet} (unavailable)</option>{/if}
				</select>
			</label>
			<label class="min-w-0">Per-order ceiling (USD)
				<input id="go-live-ceiling" inputmode="decimal" bind:value={cap} on:input={() => phrase = ''} placeholder="e.g. 250.00" class="terminal-input mt-1 block w-44 max-w-full" />
			</label>
			<label class="min-w-0">Type <strong class="text-red-400">GO LIVE</strong> to confirm
				<input id="go-live-confirm" autocomplete="off" bind:value={phrase} class="terminal-input mt-1 block w-44 max-w-full" />
			</label>
		</fieldset>
		{#if !route}<p class="text-amber-400">This wallet is unavailable. Check its registration or choose another wallet explicitly.</p>{/if}
		{#if cap && readPositionCap(cap) === undefined}<p class="text-amber-400">Enter at least $0.01 with up to two decimal places.</p>{/if}
		{#if phrase && phrase !== 'GO LIVE'}<p class="text-amber-400">Use the exact uppercase phrase with no extra spaces.</p>{/if}
	{/if}
	{#if error}
		<p role="alert" class="text-red-400">{error}</p>
		<button on:click={load} disabled={busy || loading} class="terminal-button">Retry checks</button>
	{/if}
	<div class="flex flex-wrap gap-2">
		<button on:click={submit} disabled={!ready} class="terminal-button-danger">{busy ? 'Arming…' : 'Arm ' + exchangeLabel(network)}</button>
		<button on:click={cancel} disabled={busy} class="terminal-button">Cancel</button>
	</div>
</div>
