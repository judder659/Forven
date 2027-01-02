<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { ForvenAgentModelOption } from '$lib/api';
	import { providerLabel } from '$lib/utils/agentsHub/agents';
	import { providerOfKey } from '$lib/utils/agentsHub/routing';

	/** Current choice as "provider:model_id", or '' for unset. */
	export let value = '';
	/** Every model of a connected provider. */
	export let options: ForvenAgentModelOption[] = [];
	/** Keys shown first, as the "Shortlist" group. */
	export let shortlist: Set<string> = new Set();
	/** Label of the empty choice; null means the slot cannot be left empty. */
	export let unsetLabel: string | null = null;
	export let ariaLabel = 'Model';
	export let disabled = false;
	export let compact = false;

	const dispatch = createEventDispatcher<{ change: { value: string } }>();

	function modelName(option: ForvenAgentModelOption): string {
		const label = String(option.label ?? '').trim();
		const prefix = providerLabel(option.provider);
		if (label.toLowerCase().startsWith(`${prefix.toLowerCase()} `)) return label.slice(prefix.length + 1);
		return option.model_id || label || option.key;
	}

	function fullName(option: ForvenAgentModelOption): string {
		return `${modelName(option)} · ${providerLabel(option.provider)}`;
	}

	$: known = new Map(options.map((option) => [option.key, option]));
	$: listed = options.filter((option) => shortlist.has(option.key));
	$: groups = [...new Set(options.map((option) => String(option.provider)))]
		.map((provider) => ({
			provider,
			label: providerLabel(provider),
			items: options.filter((option) => String(option.provider) === provider && !shortlist.has(option.key)),
		}))
		.filter((group) => group.items.length > 0)
		.sort((a, b) => a.label.localeCompare(b.label));
	// An assignment no picker offers stays visible, flagged: its provider is not
	// connected, or the provider's model list does not include it.
	$: orphan = value && !known.has(value) ? value : '';
	$: orphanListed = orphan ? options.some((option) => String(option.provider) === providerOfKey(orphan)) : false;
	$: orphanText = orphan
		? `${orphan.slice(orphan.indexOf(':') + 1)} · ${providerLabel(providerOfKey(orphan))} (${orphanListed ? 'not in its model list' : 'not connected'})`
		: '';
</script>

<select
	class="terminal-select"
	class:compact
	title={known.has(value) ? fullName(known.get(value)!) : orphanText || unsetLabel || undefined}
	aria-label={ariaLabel}
	{disabled}
	{value}
	on:change={(event) => dispatch('change', { value: event.currentTarget.value })}
>
	{#if unsetLabel !== null}
		<option value="">{unsetLabel}</option>
	{/if}
	{#if orphan}
		<option value={orphan}>{orphanText}</option>
	{/if}
	{#if listed.length > 0}
		<optgroup label="Shortlist">
			{#each listed as option (option.key)}
				<option value={option.key}>{fullName(option)}</option>
			{/each}
		</optgroup>
	{/if}
	{#each groups as group (group.provider)}
		<optgroup label={group.label}>
			{#each group.items as option (option.key)}
				<option value={option.key}>{modelName(option)}</option>
			{/each}
		</optgroup>
	{/each}
</select>

<style>
	select.terminal-select {
		min-width: 0;
		height: 36px;
		border-radius: 8px;
		border-color: #2b3b53;
		background-color: #0c1420;
		background-size: 16px;
		background-position: right 10px center;
		color: #e9f1fe;
		font-family: inherit;
		font-size: 13px;
		text-overflow: ellipsis;
	}
	select.compact { color: #b0c4df; }
	select:enabled:hover { border-color: #516581; }
	select:focus-visible { outline: 2px solid #8dbfff; outline-offset: 2px; }
	select:disabled { opacity: .6; cursor: not-allowed; }
</style>
