<script lang="ts">
	import { beforeNavigate, goto } from '$app/navigation';
	export let changed: () => boolean;
	export let save: (() => void) | undefined = undefined;
	let dialog: HTMLDialogElement;
	let proceed: (() => void) | null = null;
	let leaving = false;

	export function replaceDraft(next: () => void) {
		if (!changed()) return next();
		proceed = next;
		dialog.showModal();
	}
	beforeNavigate(({to, cancel, willUnload}) => {
		if (leaving || !changed()) return;
		if (willUnload || !to) {
			cancel(); // SvelteKit delegates full unload confirmation to the browser.
			return;
		}
		cancel();
		replaceDraft(() => {
			leaving = true;
			void goto(to.url).finally(() => { leaving = false; });
		});
	});

	function unload(event: BeforeUnloadEvent) {
		if (leaving || !changed()) return;
		event.preventDefault();
		event.returnValue = '';
	}
</script>
<svelte:window on:beforeunload={unload} />
<dialog bind:this={dialog} aria-labelledby="draft-title" class="max-w-[min(92vw,28rem)] rounded-lg border border-sc-line2 bg-sc-panel p-6 text-sc-ink backdrop:bg-black/70">
	<h2 id="draft-title" class="text-lg font-semibold">Unsaved changes</h2>
	<p class="my-4 text-sm text-sc-ink2">Leaving this draft will discard your changes. Stay to keep editing or save your work first.</p>
	<div class="flex flex-wrap justify-end gap-2">
		<button class="terminal-button" on:click={() => dialog.close()}>Stay</button>
		{#if save}<button class="terminal-button-primary" on:click={() => { dialog.close(); save?.(); }}>Save draft…</button>{/if}
		<button class="terminal-button-danger" on:click={() => { dialog.close(); proceed?.(); }}>Discard changes</button>
	</div>
</dialog>
