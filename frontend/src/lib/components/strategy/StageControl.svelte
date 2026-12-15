<script lang="ts">
	import { createEventDispatcher, tick } from 'svelte';
	import { promoteForvenStrategy, StageChangeError } from '$lib/api/forven';
	import { canMoveStage, lifecycleStageLabel, persistedStage } from '$lib/utils/lifecyclePresentation';
	import { addToast } from '$lib/stores/processTracker';

	export let strategyId: string;
	export let currentStage = '';
	export let pipelineStages: ReadonlyArray<{ key: string; label: string }> = [];

	const dispatch = createEventDispatcher<{ changed: { toStage: string } }>();
	let dialog: HTMLDialogElement;
	let cancel: HTMLButtonElement;
	let reasonField: HTMLTextAreaElement;
	let open = false;
	let target = '';
	let reason = '';
	let submitting = false;
	let blockReason = '';
	let pendingApproval = false;
	let reviewed: { id: string; from: string } | null = null;

	$: from = persistedStage(currentStage);
	$: if (reviewed && (reviewed.id !== strategyId || reviewed.from !== from)) close();
	$: currentIndex = pipelineStages.findIndex(stage => stage.key === from);
	$: choices = [
		...pipelineStages.map((stage, index) => ({
			...stage, action: currentIndex === -1 ? 'Revive' : index > currentIndex ? 'Promote' : 'Demote'
		})),
		{ key: 'archived', label: 'Archived', action: 'Archive' },
	].filter(stage => from && canMoveStage(from, stage.key));

	function close() {
		if (dialog?.open) dialog.close();
		open = false;
		reviewed = null;
		target = '';
		reason = '';
		blockReason = '';
		pendingApproval = false;
	}

	async function select(stage: string) {
		if (!from || submitting || (stage && !canMoveStage(from, stage))) return;
		target = stage;
		reason = '';
		blockReason = '';
		pendingApproval = false;
		await tick();
		if (stage) reasonField?.focus();
		else cancel?.focus();
	}

	function showProbation() {
		close();
		const panel = document.getElementById('probation');
		if (panel) {
			panel.focus({ preventScroll: true });
			panel.scrollIntoView({ block: 'start' });
		} else {
			addToast('Refresh the strategy to load its probation checks.', 'error');
		}
	}

	/** Open the same review from the gate card and the stage button. */
	export function openFor(stage = ''): void {
		if (!from || submitting) return;
		if (stage === 'live_graduated' || stage === 'probation') {
			showProbation();
			return;
		}
		reviewed = { id: strategyId, from };
		open = true;
		if (!dialog.open) dialog.showModal();
		void select(stage);
	}

	async function confirm(): Promise<void> {
		const review = reviewed;
		const next = target;
		if (submitting || blockReason || !review || review.id !== strategyId || review.from !== from ||
			!canMoveStage(review.from, next)) return;
		submitting = true;
		try {
			await promoteForvenStrategy(review.id, next, {
				fromStatus: review.from,
				reason: reason.trim() || 'Manual stage change from strategy details',
			});
			addToast(`${review.id} → ${lifecycleStageLabel(next)}`, 'success');
			if (review !== reviewed) return;
			close();
			dispatch('changed', { toStage: next });
		} catch (err) {
			const message = err instanceof Error ? err.message : 'Stage change unconfirmed. Refresh the strategy.';
			if (review !== reviewed) {
				addToast(`${review.id} · ${message}`, 'error');
				return;
			}
			blockReason = message;
			pendingApproval = err instanceof StageChangeError && !!err.approvalId;
			await tick();
			cancel?.focus();
		} finally {
			submitting = false;
		}
	}
</script>

<div class="flex items-center" data-testid="stage-control">
	<button
		type="button"
		data-testid="stage-control-toggle"
		class="terminal-button flex items-center gap-1.5"
		title="Change lifecycle stage"
		aria-haspopup="dialog"
		disabled={!from || submitting}
		aria-expanded={open}
		on:click={() => openFor()}
	>
		{lifecycleStageLabel(currentStage)}
		<svg class="h-3 w-3 opacity-70" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
			<path fill-rule="evenodd" d="M5.23 7.21a.75.75 0 011.06.02L10 10.94l3.71-3.71a.75.75 0 111.06 1.06l-4.24 4.24a.75.75 0 01-1.06 0L5.21 8.29a.75.75 0 01.02-1.08z" clip-rule="evenodd" />
		</svg>
	</button>
	<dialog
		bind:this={dialog}
		class="m-auto max-h-[90dvh] w-[min(92vw,25rem)] overflow-y-auto rounded-lg border border-sc-line2 bg-sc-panel p-5 text-sc-ink backdrop:bg-black/70"
		aria-labelledby="stage-review-title"
		on:cancel|preventDefault={() => { if (!submitting) close(); }}
	>
		{#if open}
			<div data-testid="stage-control-panel">
				<p class="break-words font-mono text-xs text-sc-ink3">{strategyId} · {lifecycleStageLabel(from)}</p>
				<h2 id="stage-review-title" class="mt-1 text-lg font-semibold">
					{target ? `Move to ${lifecycleStageLabel(target)}?` : 'Change stage'}
				</h2>
				{#if !target}
					<div class="mt-4 space-y-1.5">
						{#if from === 'paper' || from === 'live_graduated'}
							<button type="button" class="terminal-button-primary w-full text-left" on:click={showProbation}>
								Review probation checks
							</button>
						{/if}
						{#each choices as option (option.key)}
							<button type="button" data-testid={`stage-option-${option.key}`}
								class="terminal-button flex w-full items-center justify-between gap-4"
								on:click={() => select(option.key)}>
								<span>{option.label}</span>
								<span class={option.action === 'Archive' ? 'text-red-300' : 'text-sc-ink3'}>{option.action}</span>
							</button>
						{/each}
					</div>
				{:else}
					{#if from === 'live_graduated'}
						<p class="mt-3 text-sm text-amber-200">Review open positions on the Live desk. A stage change does not confirm that an order closed.</p>
					{/if}
					{#if target === 'archived'}
						<p class="mt-3 text-sm text-sc-ink2">Archiving stops scanning. You can recover the strategy from the Graveyard.</p>
					{:else if target === 'paper' && from !== 'live_graduated'}
						<p class="mt-3 text-sm text-sc-ink2">Paper trading simulates orders. Forven will check the evidence and request approval if required.</p>
					{/if}
					<label class="mt-4 block text-xs text-sc-ink2">
						Reason (optional)
						<textarea bind:this={reasonField} bind:value={reason} disabled={submitting || !!blockReason}
							data-testid="stage-control-reason" rows="2" maxlength="512"
							class="mt-1 w-full rounded-md border border-sc-line2 bg-sc-bg p-2 text-sm text-sc-ink"></textarea>
					</label>
					{#if blockReason}
						<div role="alert" class="mt-3 break-words rounded-md border border-amber-700/50 bg-amber-950/30 p-3 text-sm text-amber-100" data-testid="stage-control-block-reason">
							{blockReason}
							{#if pendingApproval}
								<a href="/approval" class="mt-2 block font-medium underline">Open Approvals</a>
							{/if}
						</div>
					{/if}
				{/if}
				<div class="mt-5 flex flex-wrap justify-end gap-2">
					{#if target}
						<button type="button" class="terminal-button mr-auto" disabled={submitting} on:click={() => select('')}>Back</button>
					{/if}
					<button type="button" bind:this={cancel} class="terminal-button" disabled={submitting} on:click={close}>
						{blockReason ? 'Close' : 'Cancel'}
					</button>
					{#if target && !blockReason}
						<button type="button" data-testid="stage-control-confirm" disabled={submitting}
							class={target === 'archived' ? 'terminal-button-danger' : 'terminal-button-primary'}
							on:click={confirm}>{submitting ? 'Checking…' : 'Confirm'}</button>
					{/if}
				</div>
			</div>
		{/if}
	</dialog>
</div>
