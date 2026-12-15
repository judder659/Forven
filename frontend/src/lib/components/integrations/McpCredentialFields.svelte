<script lang="ts">
	import type { CredentialField } from '$lib/utils/mcpServerDraft';

	export let rows: CredentialField[];
	export let headers = false;
	export let disabled = false;

	$: label = headers ? 'header' : 'environment variable';
</script>

<fieldset {disabled} class="min-w-0 md:col-span-2">
	<legend class="mb-1 text-sc-ink2">{headers ? 'Headers' : 'Environment variables'}</legend>
	<div class="grid min-w-0 grid-cols-1 gap-2">
		{#each rows as row, i}
			<div class="grid min-w-0 grid-cols-[minmax(0,1fr)_minmax(0,1fr)_2rem] gap-2">
				<input
					class="min-w-0 w-full rounded border border-sc-line2 bg-sc-bg px-2 py-1 font-mono"
					aria-label={`${label} ${i + 1} name`}
					bind:value={row.key}
					readonly={row.saved}
					placeholder={headers ? 'Authorization' : 'API_KEY'}
				/>
				<input
					type="password" autocomplete="off" spellcheck="false"
					class="min-w-0 w-full rounded border border-sc-line2 bg-sc-bg px-2 py-1 font-mono"
					aria-label={`${label} ${i + 1} value`}
					bind:value={row.value}
					placeholder={row.saved ? 'Keep saved value' : headers ? 'Bearer …' : 'value'}
				/>
				<button type="button" class="min-h-8 px-2 text-sc-ink3 hover:text-red-300" aria-label={`Remove ${label} ${i + 1}`}
					on:click={() => (rows = rows.filter((_, j) => j !== i))}>×</button>
			</div>
		{/each}
		<button type="button" class="justify-self-start text-xs text-sc-ink2 hover:text-sc-ink"
			on:click={() => (rows = [...rows, { key: '', value: '' }])}>+ Add {label}</button>
	</div>
</fieldset>
