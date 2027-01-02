<script lang="ts">
	// Stance preset picker for the Strategy pipeline area.
	import PipelineLimitsBlock from './PipelineLimitsBlock.svelte';
	import { SETTINGS_MANIFEST } from '$lib/settings/manifest';
	import { markField, originalValues, pendingValues } from '$lib/settings/dirty';
	import { entryValue, readByPath } from '$lib/settings/values';

	let { settings }: { settings: Record<string, unknown> } = $props();

	// The server supplies just the fields a preset owns, in the same display
	// units as the form. Do not reset an independent safety or probation setting.
	const PRESET_ID = 'pipeline.pipeline_preset';
	const presetEntry = SETTINGS_MANIFEST.find((e) => e.id === PRESET_ID);
	const pipelineEntries = SETTINGS_MANIFEST.filter(
		(e) => e.backendSection === 'pipeline' && e.id !== PRESET_ID && !e.backendPath.startsWith('probation.'),
	);
	const presetBundles = $derived(
		(settings.pipeline_presets ?? {}) as Record<string, Record<string, unknown>>,
	);

	// Values saved by older versions as "1" are ambiguous. Show exactly
	// which ceilings need review without silently changing a saved limit.
	const lossLimits = [
		['quick_screen.max_drawdown_pct', 'quick-screen drawdown'],
		['gauntlet.max_drawdown_pct', 'Gauntlet drawdown'],
		['gauntlet.mc_max_dd_p95', 'Monte Carlo drawdown'],
		['paper_trading.max_drawdown_pct', 'paper drawdown'],
		['live_graduated.decay_kill_switch_pct', 'live decay'],
		['paper_pool.retire_max_drawdown_pct', 'paper retirement drawdown'],
	];
	const fullLimits = $derived(lossLimits.filter(([path]) => {
		const id = 'pipeline.' + path;
		return Number($pendingValues[id] ?? $originalValues[id] ?? readByPath(settings, path)) >= 100;
	}).map(([, label]) => label));

	const jitterCapPath = 'robustness_thresholds.param_jitter_max_iterations';
	const jitterCapId = 'pipeline.' + jitterCapPath;
	const jitterCap = $derived(Number(
		$pendingValues[jitterCapId] ?? $originalValues[jitterCapId] ?? readByPath(settings, jitterCapPath),
	));

	function sameValue(a: unknown, b: unknown): boolean {
		if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) < 1e-9;
		if (Array.isArray(a) || Array.isArray(b)) return JSON.stringify(a) === JSON.stringify(b);
		return a === b;
	}

	function applyPreset(value: string): void {
		markField(PRESET_ID, value);
		const bundle = presetBundles[value];
		if (value === 'custom' || !bundle) return;
		for (const knob of pipelineEntries) {
			const v = readByPath(bundle, knob.backendPath);
			if (v !== undefined) markField(knob.id, v);
		}
	}
	const selected = $derived(String(
		$pendingValues[PRESET_ID] ?? $originalValues[PRESET_ID] ??
			(presetEntry ? entryValue(settings, presetEntry) : 'default'),
	));
	const editedAway = $derived.by(() => {
		const bundle = presetBundles[selected];
		if (!bundle || selected === 'custom') return false;
		// Restoring one field to its original value clears its dirty flag,
		// but still overrides a newly selected preset.
		return pipelineEntries.some((entry) => {
			if (entry.type === 'requirement') return false;
			const pending = entry.id in $pendingValues;
			if (!pending && !(PRESET_ID in $pendingValues)) return false;
			const expected = readByPath(bundle, entry.backendPath);
			const actual = pending ? $pendingValues[entry.id] : $originalValues[entry.id];
			return expected !== undefined && !sameValue(actual, expected);
		});
	});
	$effect(() => {
		if (editedAway) markField(PRESET_ID, 'custom');
	});
</script>

{#if presetEntry}
	<div class="flex items-center justify-between gap-3 py-3">
		<label for="pipeline-stance-select" class="text-sm text-sc-ink2">{presetEntry.label}</label>
		<select
			id="pipeline-stance-select"
			value={editedAway ? 'custom' : selected}
			onchange={(e) => applyPreset((e.target as HTMLSelectElement).value)}
			class="terminal-select"
		>
			{#each presetEntry.options ?? [] as opt}
				<option value={opt.value}>{opt.label}</option>
			{/each}
		</select>
	</div>
	<p class="text-xs text-sc-ink3 pb-3">{presetEntry.description}</p>
	<PipelineLimitsBlock {settings} />
	{#if jitterCap > 0 && jitterCap < 10}
		<p role="status" class="text-sm text-sc-ink pb-3">
			Parameter jitter needs 10 measured reruns. Raise Max reruns from {jitterCap} to at least 10,
			save, then retry any blocked checks.
		</p>
	{/if}
	{#if fullLimits.length}
		<p role="status" class="text-sm text-sc-ink pb-3">
			Review these 100% limits before trading live — {fullLimits.join(', ')}.
			If you meant 1%, enter 1 and save.
		</p>
	{/if}
{/if}
