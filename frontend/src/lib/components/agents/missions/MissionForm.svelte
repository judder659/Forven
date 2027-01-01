<script lang="ts">
	import { onMount } from 'svelte';
	import type {
		MissionAction, MissionCapability, MissionCommand, MissionDraft, MissionSource, ResearchMission,
	} from '$lib/api/researchMissions';
	import { providerSummary, readLimits, requestKey, sourceLabel } from './display';

	// The parent keys the form to the reviewed revision. A refresh must never
	// carry an amendment or justification over to different terms.
	export let capability: MissionCapability;
	export let mission: ResearchMission | null;
	export let action: Exclude<MissionAction, 'start' | 'resume' | 'pause'> | 'create';
	export let reservationId: string | undefined = undefined;
	export let disabled: boolean;
	export let onSubmit: (body: MissionCommand | MissionDraft) => void;
	export let onCancel: () => void;

	const headings = {
		create: 'New mission', edit: 'Edit draft', amend: 'Change limits',
		close: 'Close with report', cancel: 'Cancel mission', reconcile: 'Reconcile usage',
		handoff: 'Send for validation',
	};
	const revision = action === 'amend' && (mission?.state === 'paused' || mission?.state === 'blocked');
	const question = action === 'create' || action === 'edit' || revision;
	const budget = question || action === 'amend';
	const needsReason = action !== 'create' && action !== 'edit';
	const initial = mission?.limits;
	const originalTime = initial && new Date(initial.deadline).toISOString().slice(0, 19);

	let objective = mission?.objective ?? '';
	let source: MissionSource | '' = mission?.source ?? '';
	let strategyId = '';
	let experiments = initial?.max_experiments;
	let tokens = initial?.max_tokens;
	let usd = initial ? String(initial.max_cost_microusd / 1_000_000) : '';
	let deadline = originalTime ?? '';
	let reason = '';
	let invalid = '';
	let touched = false;
	let heading: HTMLHeadingElement;
	let questionInput: HTMLTextAreaElement;
	let setting = mission?.subject === 'setting';
	$: study = capability.phase2_enabled ? capability.settings_study : null;
	$: unavailable = setting && budget && !study;

	// Keep both unsaved drafts intact while comparing the two options.
	function snapshot() {
		return { objective, source, strategyId, experiments, tokens, usd, deadline, touched };
	}
	const drafts = new Map<boolean, ReturnType<typeof snapshot>>();
	function chooseSubject(next: boolean) {
		if (disabled || mission || setting === next || (next && !study)) return;
		drafts.set(setting, snapshot());
		setting = next;
		invalid = '';
		const saved = drafts.get(next);
		if (saved) {
			({ objective, source, strategyId, experiments, tokens, usd, deadline, touched } = saved);
		} else {
			objective = 'Would raising the queue limit from two ideas to four let one Strategy Developer finish more useful work per hour?';
			source = 'synthetic';
			strategyId = '';
			experiments = 1;
			tokens = capability.fixture_tokens;
			usd = '0';
			deadline = new Date(Date.now() + 48 * 3_600_000).toISOString().slice(0, 19);
			touched = true;
		}
	}

	onMount(() => {
		if (action !== 'create' || location.hash === '#mission-form-title') heading.focus();
	});

	export function hasChanges() {
		return touched || !!drafts.get(!setting)?.touched;
	}

	function example() {
		touched = true;
		invalid = '';
		objective = 'Does adding a volume filter to the pullback rule improve its net result in sideways markets?';
		source = 'synthetic';
		experiments = 2;
		tokens = 100_000;
		usd = '10';
		deadline = new Date(Date.now() + 48 * 3_600_000).toISOString().slice(0, 19);
		questionInput.focus();
	}

	function submit() {
		if (disabled || unavailable) return;
		invalid = '';
		try {
			if (question && (!objective.trim() || !source || !capability.sources.includes(source))) {
				throw new Error('Enter a question and choose an available data source.');
			}
			if (needsReason && !reason.trim()) throw new Error('Add a reason for this decision.');
			const limits = budget ? readLimits(experiments ?? NaN, tokens ?? NaN, usd, deadline) : undefined;
			if (limits && initial && Date.parse(limits.deadline) === Date.parse(originalTime + 'Z')) {
				// Preserve server precision on an unchanged deadline.
				limits.deadline = initial.deadline;
			}
			if (action === 'create' && source && limits) {
				if (setting && study) {
					const { setting, baseline, variant, rule_digest } = study;
					onSubmit({
						submission_id: requestKey(), objective: objective.trim(), source: 'synthetic',
						subject: 'setting', study: { setting, baseline, variant }, rule_digest, limits,
					});
					return;
				}
				const { market, timeframe, rule_digest } = capability;
				const candidate = source === 'local' ? strategyId.trim().toUpperCase() : '';
				if (candidate && !/^S[0-9]{5,16}$/.test(candidate)) throw new Error('Enter a registered strategy ID such as S00012.');
				onSubmit({
					submission_id: requestKey(), objective: objective.trim(), market, timeframe, source, rule_digest, limits,
					...(candidate && { strategy_id: candidate }),
				});
			} else if (mission && action !== 'create') {
				if (limits && initial && limits.max_experiments === initial.max_experiments
					&& limits.max_tokens === initial.max_tokens && limits.max_cost_microusd === initial.max_cost_microusd
					&& limits.deadline === initial.deadline && source === mission.source && objective.trim() === mission.objective) {
					throw new Error('Change at least one value before requesting a review.');
				}
				onSubmit({
					command_id: requestKey(), expected_version: mission.version, action,
					...(limits && { limits }),
					...(action === 'edit' && source && { objective: objective.trim(), ...(!setting && { source }) }),
					...(revision && objective.trim() !== mission.objective && { objective: objective.trim() }),
					...(revision && !setting && source && source !== mission.source && { source }),
					...(needsReason && { reason: reason.trim() }),
					...(action === 'reconcile' && { reservation_id: reservationId }),
				});
			}
		} catch (error) {
			invalid = error instanceof Error ? error.message : 'Check the fields and try again.';
		}
	}
</script>

<form
	class="terminal-card grid min-w-0 gap-4 p-4 text-[13px] text-sc-ink2"
	aria-labelledby="mission-form-title" on:submit|preventDefault={submit}
	on:input={event => { if ((event.target as HTMLInputElement).name !== 'mission-study') touched = true; }}
>
	<div class="flex flex-wrap items-center justify-between gap-2">
		<h3 id="mission-form-title" bind:this={heading} tabindex="-1" class="text-[16px] font-semibold text-sc-ink">{revision ? 'Change limits or revise the comparison' : headings[action]}</h3>
		{#if action === 'create' && !setting && capability.sources.includes('synthetic') && !touched}
			<button type="button" class="terminal-button" disabled={disabled} on:click={example}>Fill demo example</button>
		{/if}
	</div>
	{#if action === 'create' && (study || setting)}
		<fieldset disabled={disabled} class="min-w-0">
			<legend class="mb-2 font-medium text-sc-ink">What should we test?</legend>
			<div class="grid min-w-0 gap-2 sm:grid-cols-2">
				{#each [false, true] as isSetting}
					<label class="flex cursor-pointer items-start gap-2 rounded-md border p-3 hover:bg-sc-hover {setting === isSetting ? 'border-sc-accent' : 'border-sc-line2'}">
						<input type="radio" name="mission-study" class="mt-1 accent-sc-accent" checked={isSetting === setting}
							aria-label={isSetting ? 'Settings replay' : 'Strategy comparison'} disabled={isSetting && !study}
							on:change={() => chooseSubject(isSetting)} />
						<span>
							<span class="block font-medium text-sc-ink">{isSetting ? 'Settings replay' : 'Strategy comparison'}</span>
							<span class="text-xs text-sc-ink3">{isSetting ? 'Ideas in progress at once' : 'Compare trading rules on the same data'}</span>
						</span>
					</label>
				{/each}
			</div>
		</fieldset>
	{/if}
	{#if unavailable}
		<p role="alert" class="text-[#e7b24a]">Settings replay is unavailable. Your draft stays in this tab.</p>
	{/if}
	{#if revision}
		<p class="text-[#e7b24a]">Changing the question{setting ? '' : ' or source'} creates a new revision. Earlier evidence and charges stay on this mission. Review your limits before resuming.</p>
	{/if}
	{#if question}
		{#if setting}
			{#if study}
				<div class="grid gap-1 border-l-2 border-sc-accent pl-3">
					<p class="font-medium text-sc-ink">Ideas in progress at once · {study.baseline} (control) → {study.variant} (trial)</p>
					<p>{study.claim}</p>
					<p class="text-xs">{study.description}</p>
					<p class="text-xs">One idea runs at a time. The limit includes ideas waiting to start. Both settings run on the same queues in disposable profiles.</p>
				</div>
			{/if}
		{:else}
			<div class="grid gap-1 border-l-2 border-sc-accent pl-3">
				<p class="font-medium text-sc-ink">{capability.market} · {capability.timeframe} · Matched comparison</p>
				<p>{capability.claim}</p>
				<p>Control · {capability.control}</p>
				<p class="text-xs text-sc-ink3">{capability.description}</p>
				<p class="text-xs">With at least {capability.minimum_trades} closed trades per leg, a zero or negative difference at normal costs in the later period contradicts the claim.</p>
				<p class="text-xs">This mission stops after one paired comparison, even if the experiment limit is higher.</p>
			</div>
		{/if}
		<label class="grid gap-1">
			<span>Research question</span>
			<textarea class="terminal-input min-h-20" bind:this={questionInput} bind:value={objective} required maxlength="1000" rows="3" disabled={disabled}
				aria-describedby="mission-question-scope"
				placeholder="What do you want to learn from this comparison?"></textarea>
		</label>
		<p id="mission-question-scope" class="-mt-3 text-xs text-sc-ink3">{setting ? 'This question records why you are testing the fixed settings above.' : 'Your question describes the fixed comparison above. It cannot change the rule or generate new strategies.'}</p>
		{#if !setting}
			<fieldset class="min-w-0" disabled={disabled || !!mission?.strategy_id}>
				<legend class="mb-1">Data source</legend>
				<div class="grid gap-2 sm:grid-cols-2">
					{#each capability.sources as item}
						<label class="flex cursor-pointer items-start gap-2 rounded-md border border-sc-line2 p-3 hover:bg-sc-hover">
							<input class="mt-1 accent-sc-accent" type="radio" name="mission-source" value={item} bind:group={source} required aria-label={sourceLabel(item)} />
							<span>
								<span class="block font-medium text-sc-ink">{sourceLabel(item)}</span>
								<span class="text-xs text-sc-ink3">{item === 'local' ? 'Uses the candles and funding on this profile.' : 'Generated data for practice. No market evidence.'}</span>
							</span>
						</label>
					{/each}
				</div>
			</fieldset>
			{#if action === 'create' && source === 'local'}
				<label class="grid min-w-0 gap-1">
					<span>Registered strategy ID (optional)</span>
					<input class="terminal-input" type="text" bind:value={strategyId} maxlength="17" disabled={disabled}
						placeholder="S00012" aria-describedby="candidate-scope" />
				</label>
				<p id="candidate-scope" class="-mt-3 text-xs text-sc-ink3">
					Choose an existing developer candidate using this exact built-in rule. Its ID is fixed when you save.
					Starting a mission runs only the comparison. Validation needs a separate decision after a supporting result.
				</p>
			{:else if mission?.strategy_id}
				<p>This mission keeps the registered strategy ({mission.strategy_id}) and local source.</p>
			{/if}
		{/if}
	{:else if action === 'handoff'}
		<p>Send {mission?.strategy_id} through the existing validation process. It can continue after this mission stops. Its gates and checks still apply.</p>
	{:else if action === 'close'}
		<p>Keep the evidence collected so far and end the mission. A closed mission cannot resume.</p>
	{:else if action === 'cancel'}
		<p>Stop new work and request a stop for work in progress. Pending receipts can still settle.</p>
	{:else if action === 'reconcile'}
		<p>Look for a trusted usage receipt for <span class="font-plex-mono">{reservationId}</span>. This will not resend a request or clear an unsupported charge.</p>
	{/if}

	{#if budget}
		<fieldset class="min-w-0" disabled={disabled}>
			<legend class="font-medium text-sc-ink">Stop at the first limit reached</legend>
			<div class="mt-2 grid min-w-0 gap-3 sm:grid-cols-2">
				<label class="grid min-w-0 gap-1">
					<span>Experiments</span>
					<input class="terminal-input" type="number" min="1" step="1" max="100" required bind:value={experiments} />
				</label>
				<label class="grid min-w-0 gap-1">
					<span>Input and output tokens</span>
					<input class="terminal-input" type="number" min="0" step="1" max="100000000" required bind:value={tokens} />
				</label>
				<label class="grid min-w-0 gap-1">
					<span>Model cost (USD)</span>
					<input class="terminal-input" type="text" inputmode="decimal" maxlength="16" placeholder="0.00" required bind:value={usd} />
				</label>
				<label class="grid min-w-0 gap-1">
					<span>Deadline (UTC)</span>
					<input class="terminal-input min-w-0 max-w-full" type="datetime-local" step="1" required bind:value={deadline} />
				</label>
			</div>
			<p class="mt-2 text-xs text-sc-ink3">The deadline runs during pauses, up to 30 days from now. A zero dollar cap allows only verified free work.</p>
			<p class="mt-1 text-xs">{providerSummary(capability.fixture_tokens)} A lower token limit blocks the run.</p>
		</fieldset>
	{/if}
	{#if needsReason}
		<label class="grid gap-1">
			<span>Reason for this decision</span>
			<textarea class="terminal-input" bind:value={reason} maxlength="500" required rows="2" disabled={disabled}></textarea>
		</label>
	{/if}
	{#if invalid}<p role="alert" class="text-[#f2956f]">{invalid}</p>{/if}
	<div class="flex flex-wrap items-center gap-3">
		<button class="terminal-button-primary min-h-10" type="submit" disabled={disabled || unavailable}>
			{action === 'create' ? 'Save draft' : 'Review changes'}
		</button>
		{#if action === 'create'}
			<p class="text-xs text-sc-ink3">A draft waits for your start decision.</p>
		{:else}
			<button class="terminal-button min-h-10" type="button" disabled={disabled} on:click={onCancel}>Back to mission</button>
		{/if}
	</div>
</form>
