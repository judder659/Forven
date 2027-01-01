<script lang="ts">
	import type { PausedManualCounts } from '$lib/api';
	import { forvenDashboard, shellHealth } from '$lib/stores/forven';
	import { modes, reviewMode, systemModeDescription } from '$lib/stores/operatorReview';

	// Settings and the global controls must show and confirm the same snapshot.
	$: systemMode = $shellHealth === 'ready'
		? modes.find(option => option.value === $forvenDashboard?.system_mode)?.value
		: undefined;
	$: counts = $forvenDashboard?.paused_manual_counts;

	const summaries = {
		manual: 'Strict freeze',
		semi_auto: 'User-initiated',
		auto: 'Fully autonomous',
	};

	function pausedManualSummary(value?: PausedManualCounts | null): string {
		if (!value || !Number.isInteger(value.total) || value.total < 0) return 'Paused run count unavailable.';
		if (value.total === 0) return 'No queued autonomous work is currently paused.';
		if (value.total === 1) return '1 queued autonomous run is currently paused.';
		return `${value.total} queued autonomous runs are currently paused.`;
	}
</script>

<div data-testid="system-mode-card" class="space-y-3 pb-3">
	<header class="flex flex-wrap items-start justify-end gap-2">
		{#if !systemMode}
			<span role="status" class="text-xs text-sc-ink2">
				{$shellHealth === 'checking' ? 'Checking mode…' : 'Mode unavailable. Refresh the dashboard before switching.'}
			</span>
		{:else}
			<div class="text-right">
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3">
					Current mode <span class="text-sc-ink">{modes.find(option => option.value === systemMode)?.label}</span>
				</div>
				{#if systemMode === 'manual'}
					<div class="mt-1 text-[10px] text-yellow-400">{pausedManualSummary(counts)}</div>
				{/if}
			</div>
		{/if}
	</header>
	<div class="grid grid-cols-1 md:grid-cols-3 gap-2">
		{#each modes as option (option.value)}
			{@const active = systemMode === option.value}
			<button
				type="button"
				class={`rounded-md text-left border px-3 py-3 transition-colors ${
					active
						? option.value === 'auto'
							? 'border-red-600 bg-red-500/10 text-red-400'
							: option.value === 'semi_auto'
								? 'border-sc-line2 bg-sc-panel2 text-sc-ink'
								: 'border-yellow-600 bg-yellow-500/10 text-yellow-400'
						: 'border-sc-line bg-sc-panel text-sc-ink2 hover:border-sc-line2 hover:bg-sc-panel2'
				} ${!systemMode ? 'opacity-60' : ''}`}
				on:click={() => reviewMode($forvenDashboard, option.value)}
				disabled={!systemMode || active}
				aria-pressed={active}
			>
				<div class="flex items-center justify-between mb-1">
					<span class="font-bold uppercase tracking-wider text-[11px]">{option.label}</span>
					{#if active}
						<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em]">Active</span>
					{/if}
				</div>
				<div class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 mb-1">
					{summaries[option.value]}
				</div>
				<p class="text-xs leading-relaxed text-sc-ink2">{systemModeDescription(option.value)}</p>
			</button>
		{/each}
	</div>
</div>
