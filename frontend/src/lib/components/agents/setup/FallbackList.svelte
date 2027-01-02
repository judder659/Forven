<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { ForvenAgentModelOption } from '$lib/api';
	import { providerLabel } from '$lib/utils/agentsHub/agents';
	import { providerOfKey } from '$lib/utils/agentsHub/routing';
	import ModelSelect from './ModelSelect.svelte';

	/** Ordered fallback keys. */
	export let fallbacks: string[] = [];
	/** The slot's own model, so a fallback that repeats it can be called out. */
	export let primary = '';
	export let options: ForvenAgentModelOption[] = [];
	export let shortlist: Set<string> = new Set();
	export let ariaLabel = 'Fallback';
	export let disabled = false;

	const dispatch = createEventDispatcher<{ change: { fallbacks: string[] } }>();

	$: known = new Map(options.map((option) => [option.key, option]));
	$: listedProviders = new Set(options.map((option) => String(option.provider)));

	function name(key: string, option?: ForvenAgentModelOption): string {
		const model = option?.model_id || key.slice(key.indexOf(':') + 1);
		return `${model} · ${providerLabel(providerOfKey(key))}`;
	}

	function problem(key: string, providers: Set<string>): string {
		return providers.has(providerOfKey(key)) ? 'not in the provider’s model list' : 'provider not connected';
	}

	let expanded = false;
	$: if (!fallbacks.length) expanded = false;
	$: entries = fallbacks.map((key) => ({
		key,
		label: name(key, known.get(key)),
		note: !known.has(key) ? `Unavailable · ${problem(key, listedProviders)}` : key === primary ? 'Same as primary' : '',
	}));
	$: summary = entries.map(({ label, note }, index) => `${index + 1}. ${label}${note ? ' (' + note + ')' : ''}`).join('\n');

	function emit(next: string[]) {
		dispatch('change', { fallbacks: next });
	}

	function add(key: string) {
		if (!key || fallbacks.includes(key)) return;
		emit([...fallbacks, key]);
	}

	function move(index: number, step: -1 | 1) {
		const target = index + step;
		if (target < 0 || target >= fallbacks.length) return;
		const next = [...fallbacks];
		[next[index], next[target]] = [next[target], next[index]];
		emit(next);
	}

	// Re-created after every pick so the add control returns to its placeholder.
	let addNonce = 0;
	function onAdd(event: CustomEvent<{ value: string }>) {
		add(event.detail.value);
		addNonce += 1;
	}
</script>

<div class="grid min-w-0 gap-1.5">
	{#if entries.length}
		<button
			type="button"
			class="disclosure flex min-w-0 items-center gap-2 text-left"
			aria-expanded={expanded}
			aria-label={`${ariaLabel} order`}
			title={summary}
			on:click={() => expanded = !expanded}
		>
			<span class="min-w-0 flex-1 truncate">{entries[0].label}</span>
			{#if entries.length > 1}<span class="count">+{entries.length - 1}</span>{/if}
			{#if entries.some(({ note }) => note)}
				<span class="indicator" aria-hidden="true"></span>
			{/if}
			<svg class="shrink-0" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
				<path d="m6 9 6 6 6-6" />
			</svg>
		</button>
	{/if}
	{#if expanded && entries.length}
		<ol class="m-0 grid min-w-0 list-none gap-1 p-0">
			{#each entries as entry, index (entry.key)}
				<li class="flex min-w-0 flex-wrap items-center gap-1.5">
					<span class="index">{index + 1}</span>
					<span class="label" title={entry.label}>
						{entry.label}
						{#if entry.note}<small class="block">{entry.note}</small>{/if}
					</span>
					<div class="ml-auto flex items-center">
						<button type="button" aria-label={`Move ${entry.label} up`} disabled={disabled || index === 0} on:click={() => move(index, -1)}>↑</button>
						<button type="button" aria-label={`Move ${entry.label} down`} disabled={disabled || index === entries.length - 1} on:click={() => move(index, 1)}>↓</button>
						<button type="button" aria-label={`Remove ${entry.label}`} {disabled} on:click={() => emit(fallbacks.filter((item) => item !== entry.key))}>×</button>
					</div>
				</li>
			{/each}
		</ol>
	{/if}
	{#if !entries.length || expanded}
		{#key addNonce}
			<ModelSelect value="" options={options.filter((option) => !fallbacks.includes(option.key))} {shortlist} unsetLabel={entries.length ? '+ Add another fallback' : '+ Add a fallback'} {ariaLabel} {disabled} compact on:change={onAdd} />
		{/key}
	{/if}
</div>

<style>
	.disclosure {
		width: 100%;
		height: 36px;
		padding: 0 10px;
		border-radius: 8px;
		border: 1px solid #2b3b53;
		background: #0c1420;
		color: #d9e5f4;
		font-size: 13px;
	}
	.disclosure svg { color: #95a6bd; }
	.disclosure:hover, .disclosure[aria-expanded="true"] { border-color: #516581; }
	.disclosure[aria-expanded="true"] svg { transform: rotate(180deg); }
	.count {
		padding: 1px 5px;
		border-radius: 5px;
		color: #b2c9e5;
		background: #1c2a3f;
		font-size: 11px;
	}
	.indicator {
		width: 6px;
		height: 6px;
		flex: none;
		border-radius: 50%;
		background: #9daabd;
		box-shadow: 0 0 0 3px #9daabd18;
	}
	li {
		padding: 6px 8px;
		border-radius: 8px;
		background: #152133;
		color: #d9e5f4;
		font-size: 13px;
	}
	.label { flex: 1 1 112px; min-width: 0; overflow-wrap: anywhere; }
	.index, small { color: #a3b3ca; font-size: 11.5px; }
	li button { width: 24px; height: 26px; border-radius: 5px; color: #b1c3de; font-size: 16px; }
	li button:enabled:hover { color: white; background: #273852; }
	li button:disabled { opacity: .35; }
	button:focus-visible { outline: 2px solid #8dbfff; outline-offset: 2px; }
</style>
