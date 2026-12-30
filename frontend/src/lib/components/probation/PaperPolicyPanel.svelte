<script lang="ts">
	/**
	 * Tunable Paper-to-Live Qualification Policy & Evidence Audit panel (Rev 8 Sec 8a/8b/9).
	 * Lets the operator switch Balanced/Faster/Stricter/Legacy presets, tune Fast/Regular/Slow
	 * trade counts & monitored days, run a dry-run impact preview, save/rollback policy versions,
	 * and inspect the read-only paper evidence audit.
	 */
	import { onMount } from 'svelte';
	import {
		getPaperEvidenceAudit,
		getPaperPolicy,
		previewPaperPolicy,
		rollbackPaperPolicy,
		savePaperPolicy,
		type PaperEvidenceAudit,
		type PaperPolicy,
		type PaperPolicyPreview,
	} from '$lib/api/probation';

	let loading = true;
	let busy = false;
	let error = '';
	let notice = '';

	let policy: PaperPolicy | null = null;
	let presets: Record<string, PaperPolicy> = {};
	let history: PaperPolicy[] = [];
	let draft: Partial<PaperPolicy> = {};
	let preview: PaperPolicyPreview | null = null;
	let audit: PaperEvidenceAudit | null = null;
	let auditLoading = false;
	let rollbackTarget = '';

	onMount(() => {
		void load();
	});

	async function load() {
		loading = true;
		error = '';
		try {
			const res = await getPaperPolicy();
			policy = res.policy;
			presets = res.presets ?? {};
			history = res.history ?? [];
			draft = { ...res.policy };
		} catch (err) {
			error = err instanceof Error ? err.message : 'Could not load paper-to-live policy.';
		} finally {
			loading = false;
		}
	}

	function applyPreset(name: string) {
		const preset = presets[name];
		if (!preset) return;
		draft = { ...draft, ...preset, preset: name as PaperPolicy['preset'] };
		preview = null;
		notice = '';
	}

	async function runPreview() {
		if (busy) return;
		busy = true;
		error = '';
		notice = '';
		try {
			preview = await previewPaperPolicy(draft);
		} catch (err) {
			error = err instanceof Error ? err.message : 'Preview failed.';
		} finally {
			busy = false;
		}
	}

	async function handleSave() {
		if (busy) return;
		busy = true;
		error = '';
		notice = '';
		try {
			const res = await savePaperPolicy(draft);
			policy = res.policy;
			history = res.history ?? [];
			draft = { ...res.policy };
			notice = `Saved policy revision ${res.policy.version_id} (${res.policy.preset}). Existing live strategies are unaffected.`;
		} catch (err) {
			error = err instanceof Error ? err.message : 'Save failed.';
		} finally {
			busy = false;
		}
	}

	async function handleRollback() {
		if (busy || !rollbackTarget) return;
		busy = true;
		error = '';
		notice = '';
		try {
			const res = await rollbackPaperPolicy(rollbackTarget);
			policy = res.policy;
			history = res.history ?? [];
			draft = { ...res.policy };
			rollbackTarget = '';
			notice = `Rolled back to policy revision ${res.policy.version_id}.`;
		} catch (err) {
			error = err instanceof Error ? err.message : 'Rollback failed.';
		} finally {
			busy = false;
		}
	}

	async function loadAudit() {
		if (auditLoading) return;
		auditLoading = true;
		error = '';
		try {
			audit = await getPaperEvidenceAudit();
		} catch (err) {
			error = err instanceof Error ? err.message : 'Evidence audit failed.';
		} finally {
			auditLoading = false;
		}
	}
</script>

<div class="rounded-md border border-sc-line bg-sc-panel p-4 space-y-3" data-testid="paper-policy-panel">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<div>
			<h2 class="text-[14px] font-semibold text-sc-ink">Paper-to-Live Qualification &amp; First-Live Verification</h2>
			<p class="text-[11px] text-sc-ink3">
				Pace-tiered paper confirmation for new promotions plus single-trade live execution verification. Existing live strategies stay at 100% shared-pool size.
			</p>
		</div>
		{#if policy}
			<span class="rounded border border-sc-line2 px-2 py-0.5 font-plex-mono text-[10px] text-sc-ink2">
				{policy.preset.toUpperCase()} · v{policy.version_id}
			</span>
		{/if}
	</div>

	{#if error}
		<div role="alert" class="rounded border border-red-800 bg-red-900/20 px-3 py-1.5 text-xs text-red-300">{error}</div>
	{/if}
	{#if notice}
		<div role="status" class="rounded border border-emerald-700/60 bg-emerald-950/30 px-3 py-1.5 text-xs text-emerald-200">{notice}</div>
	{/if}

	{#if loading}
		<div class="text-xs text-sc-ink3">Loading paper-to-live policy…</div>
	{:else if policy}
		<div class="flex flex-wrap items-center gap-1.5">
			<span class="text-[11px] text-sc-ink3 mr-1">Presets:</span>
			{#each ['balanced', 'faster', 'stricter', 'legacy'] as name}
				<button
					type="button"
					class="rounded border px-2.5 py-1 text-[11px] capitalize transition-colors {draft.preset === name ? 'border-emerald-500/70 bg-emerald-500/15 text-emerald-200' : 'border-sc-line text-sc-ink2 hover:bg-sc-raise'}"
					on:click={() => applyPreset(name)}
				>
					{name}
				</button>
			{/each}
		</div>

		<div class="grid gap-3 md:grid-cols-3 text-xs">
			<div class="rounded border border-sc-line bg-sc-bg/40 p-2.5 space-y-2">
				<div class="font-medium text-sc-ink">Fast (&ge; {draft.fast_pace_per_month ?? 12} trades/mo)</div>
				<div class="grid grid-cols-2 gap-2">
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Closed trades</span>
						<input type="number" min="1" max="100" bind:value={draft.fast_trades} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Min days</span>
						<input type="number" min="0" max="365" bind:value={draft.fast_days} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
				</div>
			</div>

			<div class="rounded border border-sc-line bg-sc-bg/40 p-2.5 space-y-2">
				<div class="font-medium text-sc-ink">Regular ({draft.regular_pace_per_month ?? 3}–{draft.fast_pace_per_month ?? 12} /mo)</div>
				<div class="grid grid-cols-2 gap-2">
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Closed trades</span>
						<input type="number" min="1" max="100" bind:value={draft.regular_trades} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Min days</span>
						<input type="number" min="0" max="365" bind:value={draft.regular_days} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
				</div>
			</div>

			<div class="rounded border border-sc-line bg-sc-bg/40 p-2.5 space-y-2">
				<div class="font-medium text-sc-ink">Slow (&lt; {draft.regular_pace_per_month ?? 3} trades/mo)</div>
				<div class="grid grid-cols-2 gap-2">
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Closed trades</span>
						<input type="number" min="1" max="100" bind:value={draft.slow_trades} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
					<label class="grid gap-1 text-[11px] text-sc-ink3">
						<span>Min days</span>
						<input type="number" min="0" max="365" bind:value={draft.slow_days} class="rounded border border-sc-line bg-sc-panel px-2 py-1 font-plex-mono text-sc-ink" />
					</label>
				</div>
			</div>
		</div>

		<div class="flex flex-wrap items-center gap-4 text-xs text-sc-ink2 pt-1">
			<label class="flex items-center gap-2">
				<span>First-live confirmation cycles (1–5):</span>
				<input type="number" min="1" max="5" bind:value={draft.first_live_cycles} class="w-16 rounded border border-sc-line bg-sc-bg px-2 py-1 font-plex-mono text-sc-ink" />
			</label>
			<label class="flex items-center gap-2 cursor-pointer">
				<input type="checkbox" bind:checked={draft.r_loss_holds_enabled} />
				<span>Enforce R-multiple loss holds ({draft.max_cumulative_r_loss ?? -5}R cum / {draft.max_peak_drawdown_r ?? 10}R DD)</span>
			</label>
		</div>

		<div class="flex flex-wrap items-center gap-2 pt-1">
			<button type="button" class="rounded border border-sc-line px-3 py-1.5 text-xs text-sc-ink hover:bg-sc-raise disabled:opacity-50" disabled={busy} on:click={runPreview}>
				{busy ? 'Running…' : 'Preview impact (dry-run)'}
			</button>
			<button type="button" class="rounded border border-emerald-600/70 bg-emerald-600/20 px-3 py-1.5 text-xs font-medium text-emerald-100 hover:bg-emerald-600/30 disabled:opacity-50" disabled={busy} on:click={handleSave}>
				Save policy
			</button>
			<button type="button" class="rounded border border-sc-line px-3 py-1.5 text-xs text-sc-ink2 hover:bg-sc-raise disabled:opacity-50" disabled={auditLoading} on:click={loadAudit}>
				{auditLoading ? 'Auditing…' : 'Audit paper evidence'}
			</button>
			{#if history.length > 1}
				<div class="ml-auto flex items-center gap-1.5 text-xs">
					<select bind:value={rollbackTarget} class="rounded border border-sc-line bg-sc-bg px-2 py-1 text-xs text-sc-ink">
						<option value="">Rollback to…</option>
						{#each [...history].reverse().slice(1, 10) as h}
							<option value={h.version_id}>v{h.version_id} ({h.preset})</option>
						{/each}
					</select>
					<button type="button" class="rounded border border-sc-line px-2 py-1 text-xs text-sc-ink2 hover:bg-sc-raise disabled:opacity-50" disabled={busy || !rollbackTarget} on:click={handleRollback}>
						Restore
					</button>
				</div>
			{/if}
		</div>

		{#if preview}
			<div class="rounded border border-sc-line2 bg-sc-bg/50 p-3 space-y-2 text-xs" data-testid="paper-policy-preview">
				<div class="flex flex-wrap items-center justify-between gap-2">
					<span class="font-medium text-sc-ink">Dry-run impact across {preview.total_paper_strategies} paper strategies</span>
					<span class="font-plex-mono text-sc-ink2">
						Preliminary paper counts exclude account and final approval checks. Current <b>{preview.current_qualifying_count}</b> → Candidate: <b class="text-emerald-300">{preview.candidate_qualifying_count}</b> ({preview.delta >= 0 ? `+${preview.delta}` : preview.delta})
					</span>
				</div>
				{#if Object.keys(preview.candidate_block_reasons).length > 0}
					<div class="flex flex-wrap gap-2 text-[11px] text-sc-ink3">
						{#each Object.entries(preview.candidate_block_reasons) as [reason, count]}
							<span class="rounded border border-sc-line px-1.5 py-0.5 font-plex-mono">{reason}: {count}</span>
						{/each}
					</div>
				{/if}
			</div>
		{/if}

		{#if audit}
			<div class="rounded border border-sc-line2 bg-sc-bg/50 p-3 space-y-2 text-xs" data-testid="paper-evidence-audit">
				<div class="font-medium text-sc-ink">Paper Evidence Audit ({audit.counts.total_paper} strategies in paper)</div>
				<div class="grid grid-cols-2 gap-2 sm:grid-cols-5 font-plex-mono text-[11px]">
					<div class="rounded border border-sc-line p-2"><div class="text-sc-ink3">Paper-only ref</div><div class="text-sc-ink text-sm">{audit.counts.paper_only_reference}</div></div>
					<div class="rounded border border-sc-line p-2"><div class="text-sc-ink3">Engine mismatch</div><div class="text-sc-ink text-sm">{audit.counts.engine_mismatch}</div></div>
					<div class="rounded border border-sc-line p-2"><div class="text-sc-ink3">Stale validation</div><div class="text-sc-ink text-sm">{audit.counts.stale_validation}</div></div>
					<div class="rounded border border-emerald-700/50 p-2"><div class="text-emerald-300">Current ready</div><div class="text-emerald-200 text-sm">{audit.counts.current_ready}</div></div>
					<div class="rounded border border-sc-line p-2"><div class="text-sc-ink3">Closed paper trades</div><div class="text-sc-ink text-sm">{audit.counts.with_qualifying_paper_trades}</div></div>
				</div>
			</div>
		{/if}
	{/if}
</div>
