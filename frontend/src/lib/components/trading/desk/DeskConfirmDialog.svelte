<script lang="ts" context="module">
	export interface ConfirmSpec {
		title: string;
		/** Real-money or side-effect warning shown above the rows. */
		warn?: string;
		rows: Array<[string, string]>;
		cta: string;
		/** Styles the confirm button as destructive (closes, flips, live opens). */
		danger?: boolean;
		run: () => Promise<void>;
	}
</script>

<script lang="ts">
	import { createEventDispatcher, onMount, tick } from 'svelte';

	export let spec: ConfirmSpec;
	export let busy = false;
	export let live = false;

	const dispatch = createEventDispatcher<{ cancel: void; confirm: void }>();
	let cancelButton: HTMLButtonElement;
	let confirmButton: HTMLButtonElement;
	let dialog: HTMLDivElement;
	let opener: Element | null;

	$: if (busy && dialog) dialog.focus();

	onMount(() => {
		opener = document.activeElement;
		cancelButton?.focus();
	});

	// Restore focus only on explicit cancellation. A stale review can disappear
	// because the underlying strategy, account or position has changed.
	async function cancel() {
		if (busy) return;
		dispatch('cancel');
		await tick();
		if (opener instanceof HTMLElement && opener.isConnected && !opener.matches(':disabled')
			&& document.activeElement === document.body) opener.focus();
	}

	function onKey(event: KeyboardEvent) {
		if (event.key === 'Escape') void cancel();
		if (event.key !== 'Tab') return;
		if (busy) {
			event.preventDefault();
			dialog.focus();
		} else if (event.shiftKey && document.activeElement === cancelButton) {
			event.preventDefault();
			confirmButton.focus();
		} else if (!event.shiftKey && document.activeElement === confirmButton) {
			event.preventDefault();
			cancelButton.focus();
		}
	}
</script>

<svelte:window on:keydown={onKey} />

<div
	class="desk-review-overlay fixed inset-0 z-50 grid place-items-center bg-[#040507]/70 p-2 sm:p-4"
	role="presentation"
	on:click={(event) => { if (event.target === event.currentTarget) void cancel(); }}
>
	<div bind:this={dialog} tabindex="-1" class="grid w-full min-w-0 max-w-md max-h-[calc(100dvh-2rem)] overflow-y-auto gap-2 sm:gap-3 rounded-lg border border-sc-line2 bg-[#0b0d11] p-2 sm:p-4 shadow-2xl [overflow-wrap:anywhere]" role="dialog" aria-modal="true" aria-labelledby="desk-confirm-title" data-testid="desk-confirm">
		<h2 id="desk-confirm-title" class="text-[15px] font-semibold text-sc-ink">{spec.title}</h2>
		{#if spec.warn}
			<div class={`rounded border px-2.5 py-2 text-[12px] ${live ? 'border-[#e5574f]/45 bg-[#e5574f]/10 text-[#f3b1ab]' : 'border-sc-line2 bg-sc-panel2 text-sc-ink2'}`}>{spec.warn}</div>
		{/if}
		<div class="grid gap-1">
			{#each spec.rows as [key, value]}
				<div class="grid grid-cols-1 min-[360px]:grid-cols-[minmax(0,1fr)_minmax(0,2fr)] gap-x-3 text-[12px]">
					<span class="text-sc-ink3">{key}</span>
					<span class="min-[360px]:text-right font-plex-mono text-sc-ink">{value}</span>
				</div>
			{/each}
		</div>
		<div class="sticky bottom-0 flex flex-wrap justify-end gap-2 bg-[#0b0d11]">
			<button bind:this={cancelButton} type="button" class="rounded-md border border-sc-line2 bg-sc-panel2 px-3 py-1.5 text-[12.5px] font-medium text-sc-ink hover:border-sc-ink4 disabled:opacity-50" disabled={busy} on:click={cancel}>Cancel</button>
			<button
				bind:this={confirmButton}
				type="button"
				class={`rounded-md border px-3 py-1.5 text-[12.5px] font-medium disabled:opacity-50 ${spec.danger ? 'border-[#e5574f]/60 bg-[#e5574f]/15 text-[#f6b4ae] hover:bg-[#e5574f]/25' : 'border-sc-ink4 bg-sc-raise text-sc-ink hover:border-sc-ink3'}`}
				disabled={busy}
				on:click={() => dispatch('confirm')}
				data-testid="desk-confirm-go"
			>{busy ? 'Working…' : spec.cta}</button>
		</div>
	</div>
</div>

<style>
	/* The shell normally stacks page content below the floating Helper.
	   A review must cover it so both choices remain unobstructed at high zoom. */
	:global(main:has(.desk-review-overlay)) {
		z-index: 60;
	}
</style>
