<script lang="ts">
	/**
	 * Tunable Shared Capital Pool sizing basis & independent budget controls on /risk.
	 */
	import { onMount } from 'svelte';
	import {
		getLiveNetting,
		updateSharedPoolSettings,
		type SharedPoolSnapshot,
	} from '$lib/api/liveNetting';
	import { fmtUsd } from '$lib/utils/tradingDesk/format';

	let pool: SharedPoolSnapshot | null = null;
	let loading = true;
	let busy = false;
	let error = '';
	let notice = '';

	let sizingSharePct = 20;
	let sizingAnchorUsd = 125;
	let maxTotalRiskPct = 5.0;
	let maxCoinRiskPct = 1.5;
	let maxEmergencyRiskPct = 10.0;
	let maxOutageCoinRiskPct = 3.5;

	onMount(() => {
		void load();
	});

	async function load() {
		loading = true;
		error = '';
		try {
			const status = await getLiveNetting();
			pool = status.shared_pool ?? null;
			if (pool) {
				sizingSharePct = pool.sizing_share_pct ?? 20;
				sizingAnchorUsd = pool.sizing_anchor_usd ?? 125;
				maxTotalRiskPct = pool.max_total_risk_pct ?? 5.0;
				maxCoinRiskPct = pool.max_coin_risk_pct ?? 1.5;
				maxEmergencyRiskPct = pool.max_emergency_risk_pct ?? 10.0;
				maxOutageCoinRiskPct = pool.max_outage_coin_risk_pct ?? 3.5;
			}
		} catch (err) {
			error = err instanceof Error ? err.message : 'Could not load shared pool settings.';
		} finally {
			loading = false;
		}
	}

	async function save() {
		if (busy) return;
		busy = true;
		error = '';
		notice = '';
		try {
			const res = await updateSharedPoolSettings({
				sizing_share_pct: Number(sizingSharePct),
				sizing_anchor_usd: Number(sizingAnchorUsd),
				max_total_risk_pct: Number(maxTotalRiskPct),
				max_coin_risk_pct: Number(maxCoinRiskPct),
				max_emergency_risk_pct: Number(maxEmergencyRiskPct),
				max_outage_coin_risk_pct: Number(maxOutageCoinRiskPct),
			});
			pool = res.shared_pool ?? pool;
			notice = `Updated shared pool settings (sizing basis ${pool?.sizing_share_pct ?? sizingSharePct}% · ${fmtUsd(pool?.sizing_basis_usd ?? null)}). Applies to new entries immediately.`;
		} catch (err) {
			error = err instanceof Error ? err.message : 'Could not update shared pool settings.';
		} finally {
			busy = false;
		}
	}
</script>

{#if !loading && pool?.active}
<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3" data-testid="shared-pool-settings-panel">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h2 class="text-[14px] font-semibold text-sc-ink">Shared Capital Pool Sizing &amp; Independent Risk Budgets</h2>
			<p class="text-[11px] text-sc-ink3">
				Overlapping sizing bases bounded independently by normal stop risk (5%), per-coin stop risk (1.5%), catastrophic emergency crash exposure (10%), and actual margin (80%).
			</p>
		</div>
		<span class="rounded border border-emerald-700/60 bg-emerald-950/30 px-2 py-0.5 font-plex-mono text-[10px] text-emerald-200">
			Basis {fmtUsd(pool.sizing_basis_usd)} ({pool.sizing_share_pct}%)
		</span>
	</div>

	{#if error}
		<div role="alert" class="rounded border border-red-800 bg-red-900/20 px-3 py-1.5 text-xs text-red-300">{error}</div>
	{/if}
	{#if notice}
		<div role="status" class="rounded border border-emerald-700/60 bg-emerald-950/30 px-3 py-1.5 text-xs text-emerald-200">{notice}</div>
	{/if}

	<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-6 text-xs">
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Sizing share (% equity)</span>
			<input type="number" step="1" min="1" max="50" bind:value={sizingSharePct} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Small-account anchor ($)</span>
			<input type="number" step="5" min="0" max="250" bind:value={sizingAnchorUsd} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Normal stop cap (% eq)</span>
			<input type="number" step="0.25" min="0.5" max="5" bind:value={maxTotalRiskPct} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Coin normal cap (% eq)</span>
			<input type="number" step="0.25" min="0.25" max="1.5" bind:value={maxCoinRiskPct} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Emergency crash cap (% eq)</span>
			<input type="number" step="0.5" min="2" max="10" bind:value={maxEmergencyRiskPct} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
		<label class="grid gap-1 text-[11px] text-sc-ink3">
			<span>Coin emergency cap (% eq)</span>
			<input type="number" step="0.25" min="1" max="3.5" bind:value={maxOutageCoinRiskPct} class="rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
		</label>
	</div>

	<div class="flex flex-wrap items-center gap-2 pt-0.5">
		<span class="text-[11px] text-sc-ink3">Quick basis:</span>
		{#each [15, 20, 25, 30] as pct}
			<button
				type="button"
				class="rounded border px-2 py-0.5 font-plex-mono text-[11px] {Number(sizingSharePct) === pct ? 'border-emerald-500/70 bg-emerald-500/15 text-emerald-200' : 'border-sc-line text-sc-ink2 hover:bg-sc-raise'}"
				on:click={() => (sizingSharePct = pct)}
			>
				{pct}%
			</button>
		{/each}
		<button
			type="button"
			class="ml-auto rounded border border-emerald-600/70 bg-emerald-600/20 px-3 py-1 text-xs font-medium text-emerald-100 hover:bg-emerald-600/30 disabled:opacity-50"
			disabled={busy}
			on:click={save}
		>
			{busy ? 'Saving…' : 'Save pool settings'}
		</button>
	</div>
</div>
{/if}
