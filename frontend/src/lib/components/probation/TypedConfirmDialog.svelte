<script lang="ts">
	import { createEventDispatcher, onMount, tick } from 'svelte';

	export let title: string;
	export let phrase: string;
	export let message = '';
	export let confirmLabel = 'Confirm';
	export let busy = false;
	export let errorMessage: string | null = null;
	export let notes: string[] = [];
	export let askReason = false;
	export let danger = false;

	const dispatch = createEventDispatcher<{ cancel: void; confirm: { phrase: string; reason: string } }>();

	let typed = '';
	let reason = '';
	let input: HTMLInputElement;
	let modal: HTMLDialogElement;

	$: phraseOk = typed.trim().toUpperCase() === phrase.toUpperCase();

	onMount(() => {
		const origin = document.activeElement;
		if (modal.showModal) modal.showModal();
		else modal.setAttribute('open', '');
		void tick().then(() => input?.focus());
		return () => {
			modal?.close?.();
			if (origin instanceof HTMLElement && origin.isConnected) origin.focus();
		};
	});

	function confirm() {
		if (busy || !phraseOk) return;
		dispatch('confirm', { phrase: typed.trim().toUpperCase(), reason: reason.trim() });
	}
</script>

<dialog
	bind:this={modal}
	class="m-auto max-h-[90dvh] w-[calc(100%-2rem)] max-w-md overflow-y-auto rounded-lg border bg-sc-panel p-0 shadow-2xl backdrop:bg-[#040507]/70 {danger ? 'border-[#e5574f]/50' : 'border-amber-400/50'}"
	aria-labelledby="typed-confirm-title"
	data-testid="typed-confirm-dialog"
	on:cancel={(event) => { event.preventDefault(); if (!busy) dispatch('cancel'); }}
	on:click={(event) => { if (event.target === modal && !busy) dispatch('cancel'); }}
>
	<div class="grid gap-3 p-4 [overflow-wrap:anywhere]">
		<h2 id="typed-confirm-title" class="text-[15px] font-semibold text-sc-ink">{title}</h2>
		{#if message}
			<div class="rounded border px-2.5 py-2 text-[12px] {danger ? 'border-[#e5574f]/45 bg-[#e5574f]/10 text-[#f3b1ab]' : 'border-amber-400/40 bg-amber-400/10 text-amber-100'}">{message}</div>
		{/if}
		{#each notes as note}
			<div class="text-[12px] text-sc-ink2">{note}</div>
		{/each}
		{#if askReason}
			<label class="grid gap-1 text-[12px] text-sc-ink3">
				<span>Reason (optional, kept in the history)</span>
				<input type="text" bind:value={reason} class="terminal-input" data-testid="typed-confirm-reason" />
			</label>
		{/if}
		<label class="grid gap-1 text-[12px] text-sc-ink3">
			<span>Type <span class="font-semibold {danger ? 'text-red-400' : 'text-amber-300'}">{phrase}</span> to confirm</span>
			<input
				bind:this={input}
				type="text"
				bind:value={typed}
				placeholder={phrase}
				class="terminal-input"
				data-testid="typed-confirm-phrase"
				on:keydown={(event) => { if (event.key === 'Enter') confirm(); }}
			/>
		</label>
		{#if errorMessage}
			<div class="rounded border border-red-800 bg-red-900/20 px-2.5 py-2 text-[12px] text-red-300" role="alert" data-testid="typed-confirm-error">{errorMessage}</div>
		{/if}
		<div class="flex flex-wrap justify-end gap-2">
			<button type="button" class="rounded border border-sc-line px-3 py-1.5 text-[12px] text-sc-ink2 hover:bg-sc-raise" disabled={busy} on:click={() => dispatch('cancel')}>Cancel</button>
			<button
				type="button"
				class="rounded border px-3 py-1.5 text-[12px] font-semibold disabled:cursor-not-allowed disabled:opacity-75 {danger ? 'border-red-700 bg-red-900/40 text-red-100 hover:bg-red-900/60' : 'border-amber-500/60 bg-amber-500/20 text-amber-100 hover:bg-amber-500/30'}"
				disabled={busy || !phraseOk}
				data-testid="typed-confirm-submit"
				on:click={confirm}
			>{busy ? 'Working…' : confirmLabel}</button>
		</div>
	</div>
</dialog>
