<script lang="ts">
	import type { PolicyChange, ResearchMode, ResearchPolicy, ResearchScope } from '$lib/api/researchPolicy';
	import { readLimits } from './display';

	export let policy: ResearchPolicy;
	export let disabled: boolean;
	export let review: (change: PolicyChange) => void;
	export let cancel: () => void;

	const scopes: Record<ResearchScope, string> = {
		paper_gap: 'Paper gap follow-up',
		btc_overlap: 'Local BTC study after confirmed overlap',
		btc_range_gap: 'Local BTC study after a confirmed range gap',
		queue_replay: 'Creation queue replay',
		synthetic: 'Synthetic volume comparison',
	};
	const initial = policy.grant;
	let mode: ResearchMode = initial ? policy.mode : 'assisted';
	let chosen = initial?.scopes.filter((s): s is ResearchScope => s in scopes) ?? [];
	let end = new Date(Date.now() + 14 * 86_400_000).toISOString().slice(0, 16);
	let experiments = initial?.max_experiments ?? 1;
	let slots = initial?.concurrency ?? 1;
	let daily = initial?.daily_tokens ?? 16;
	let weekly = initial?.weekly_tokens ?? 16;
	let issue = '';

	function submit() {
		if (disabled) return;
		issue = '';
		const expected_version = policy.version;
		if (mode === 'directed') return review({ expected_version, mode, grant: null });
		if (mode !== 'assisted' && mode !== 'autonomous') return;
		try {
			const limits = readLimits(experiments, daily, '0', end);
			if (!chosen.length) throw new Error('Select at least one research scope.');
			if (!Number.isInteger(weekly) || weekly < daily || weekly > 100_000_000)
				throw new Error('The weekly token limit must cover at least one daily limit.');
			if ((chosen.includes('btc_overlap') || chosen.includes('btc_range_gap')) && (!chosen.includes('paper_gap') || limits.max_experiments < 2 || limits.max_tokens < 16))
				throw new Error('Select paper follow-up and allow at least two experiments and 16 daily tokens for the BTC study.');
			const today = new Date();
			const weekEnd = Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() + 8);
			if (chosen.includes('paper_gap') && Date.parse(limits.deadline) <= weekEnd)
				throw new Error('Allow seven full UTC days after today for the paper check.');
			review({
				expected_version, mode, grant: {
					expires_at: limits.deadline, scopes: [...chosen], max_experiments: limits.max_experiments,
					concurrency: slots, daily_tokens: limits.max_tokens, weekly_tokens: weekly,
					daily_microusd: 0, weekly_microusd: 0, planning_daily_microusd: 0,
					allowed_models: [], destinations: ['local'],
				},
			});
		} catch (error) {
			issue = error instanceof Error ? error.message : 'Check the research limits.';
		}
	}
</script>

<form class="grid min-w-0 gap-3 rounded-md border border-sc-line2 bg-sc-bg p-3" on:submit|preventDefault={submit}>
	<label class="grid gap-1 font-medium text-sc-ink">Research mode
		<select class="terminal-select w-full" bind:value={mode} {disabled}>
			<option value="directed">Directed</option>
			<option value="assisted">Assisted</option>
			<option value="autonomous">Autonomous</option>
		</select>
	</label>
	{#if mode === 'directed'}
		<p>Return to operator requests only. The current grant and pending permissions will end.</p>
	{:else}
		<p>{mode === 'assisted' ? 'Review each proposal before work starts.' : 'Allow eligible work to start without individual approval.'}
			Each new grant replaces the previous one. This pilot uses local data and offline comparisons.</p>
		{#if policy.system_hold}<p class="text-[#e7b24a]">{policy.system_hold}</p>{/if}
		<fieldset class="grid min-w-0 gap-1" {disabled}>
			<legend class="mb-1 font-medium text-sc-ink">Allowed work</legend>
			{#each Object.entries(scopes) as [scope, name]}
				<label class="flex min-h-8 items-center gap-2">
					<input type="checkbox" value={scope} bind:group={chosen} />{name}
				</label>
			{/each}
			<p class="text-xs text-sc-ink3">Paper follow-up checks one more complete week. Queue replay compares two and four slots. The synthetic control uses BTC/USDT 4h.</p>
			{#if chosen.includes('btc_range_gap')}
				<p class="text-xs text-sc-ink2">If the paper book still has no entries during observed sideways BTC markets, compare a BTC/USDT 4h pullback with and without a volume filter.</p>
			{/if}
			{#if chosen.includes('btc_overlap')}
				<p class="text-xs text-sc-ink2">If two BTC strategies still overlap, run one paired BTC/USDT 4h volume test on local selection data.</p>
			{/if}
			{#if chosen.includes('btc_range_gap') || chosen.includes('btc_overlap')}
				<p class="text-xs text-sc-ink2">Both BTC permissions share one local study per grant. A matching paper investigation reserves a second experiment for the study. It cannot register a strategy or change the book.</p>
			{/if}
		</fieldset>
		<div class="grid min-w-0 gap-2 sm:grid-cols-2 lg:grid-cols-4">
			<label class="grid gap-1">Experiment limit<input class="terminal-input w-full" type="number" min="1" max="100" required {disabled} bind:value={experiments} /></label>
			<label class="grid gap-1">Concurrent slots<input class="terminal-input w-full" type="number" min="1" max="4" required {disabled} bind:value={slots} /></label>
			<label class="grid gap-1">Daily token limit<input class="terminal-input w-full" type="number" min="0" max="100000000" required {disabled} bind:value={daily} /></label>
			<label class="grid gap-1">Weekly token limit<input class="terminal-input w-full" type="number" min="0" max="100000000" required {disabled} bind:value={weekly} /></label>
			<label class="grid min-w-0 gap-1 sm:col-span-2">Grant expiry (UTC)<input class="terminal-input min-w-0 max-w-full" type="datetime-local" required {disabled} bind:value={end} /></label>
		</div>
		<p class="text-xs text-sc-ink3">Each comparison uses 16 simulated tokens. Limits reset at midnight UTC and on Monday. Grants last up to 30 days. This form sets every spending limit to $0 and permits no external models.</p>
	{/if}
	{#if issue}<p role="alert" class="text-[#e7b24a]">{issue}</p>{/if}
	<div class="flex flex-wrap gap-2">
		<button type="submit" class="terminal-button" disabled={disabled || (mode !== 'directed' && !!policy.system_hold)}>{mode === 'directed' ? 'Review change' : 'Review grant'}</button>
		<button type="button" class="terminal-button" {disabled} on:click={cancel}>Discard changes</button>
	</div>
</form>
