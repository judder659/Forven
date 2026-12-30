<script lang="ts">
	import { listTrials, portfolioError, registerTrial, trialPlan, type TrialPlan, type TrialRow } from '$lib/api/portfolio';
	import { label, usd, utcStamp, viewLink } from './display';

	let trials: TrialRow[] | null = null;
	let plan: TrialPlan | null = null;
	let saved = '';
	let problem = '';
	let busy = false;
	let readVersion = 0;
	const button = 'min-h-10 rounded border border-sc-line2 bg-sc-panel2 px-3 font-medium text-sc-ink hover:bg-sc-hover disabled:opacity-50';

	async function refresh() {
		const current = ++readVersion;
		try {
			const log = await listTrials();
			if (current === readVersion) trials = log.items;
		} catch (err) {
			if (current === readVersion) problem = portfolioError(err);
		}
	}

	async function download(id?: string) {
		problem = '';
		try {
			const template = await trialPlan(id);
			const url = URL.createObjectURL(new Blob([JSON.stringify(template, null, 2)], {type: 'application/json'}));
			const a = document.createElement('a');
			a.href = url;
			a.download = `forven-plan-${id?.slice(0, 12) ?? 'example'}.json`;
			a.click();
			setTimeout(() => URL.revokeObjectURL(url), 1000);
		} catch (err) { problem = portfolioError(err); }
	}

	async function load(file?: File) {
		plan = null;
		problem = saved = '';
		if (!file || busy) return;
		busy = true;
		try {
			if (file.size > 4_000_000) throw new SyntaxError();
			const input = JSON.parse(await file.text());
			if (input?.policy?.scope?.network !== 'simulation' || !input?.standards || input.frames
				|| !['horizon_after_decision_ms','markout_after_arrival_ms','benchmark_tolerance_ms']
					.every(k => Number.isSafeInteger(input.standards[k]))
				|| !Array.isArray(input.profiles) || !Array.isArray(input.expected_scans)
				|| !['shadow', 'paper', 'replay'].includes(input.mode)
				|| ['primary', 'benchmark'].some(k => typeof input.standards[k] !== 'string')) throw new SyntaxError();
			plan = input;
		} catch {
			problem = 'Choose a simulation plan without market data, up to 4 MB. Use the template for the required fields.';
		} finally { busy = false; }
	}

	async function submit() {
		if (!plan || busy || saved) return;
		problem = '';
		busy = true;
		try {
			const result = await registerTrial(plan);
			saved = result.trial_id;
			await refresh();
		} catch (err) { problem = portfolioError(err); }
		finally { busy = false; }
	}
</script>

<details class="min-w-0 border-b border-sc-line text-xs leading-5 [overflow-wrap:anywhere]"
	on:toggle={(e) => { if (e.currentTarget.open) void refresh(); }}>
	<summary class="min-h-8 cursor-pointer text-sc-accent">Register a forward comparison</summary>
	<div class="mb-3 grid min-w-0 gap-3">
		<p>Before evaluation starts, save one simulation plan with the methods, sizing profiles, starting capital, fees, decision times and pass criteria. The example uses synthetic assumptions. Replace them with your research design and use simulated account aliases.</p>
		<div class="flex min-w-0 flex-wrap items-center gap-2">
			<button class={button} on:click={() => download()}>Download plan template</button>
			<input type="file" accept=".json,application/json" aria-label="Forward plan file" disabled={busy}
				class="min-w-0 max-w-full" on:change={e => load(e.currentTarget.files?.[0])} />
		</div>
		{#if plan}
			<div class="grid gap-2 rounded border border-sc-line bg-sc-panel2 p-3">
				<b class="text-sm text-sc-ink">{label(plan.standards.primary)} vs {label(plan.standards.benchmark)} · {label(plan.mode)}</b>
				{#if plan.profiles.length && plan.profiles.every(profile => profile?.position_rules)}
					<p>Position rules declared for every profile. Supply raw triggers, including those the original strategy skipped while invested.</p>
				{:else}
					<p class="text-amber-300">Position rules are missing. The comparison will remain exploratory.</p>
				{/if}
				<dl class="grid gap-1 md:grid-cols-2">
					<div><dt>Evaluation starts</dt><dd class="text-sc-ink">{utcStamp(plan.standards.evaluation_ms)}</dd></div>
					<div><dt>Evaluation ends</dt><dd class="text-sc-ink">{utcStamp(plan.standards.end_ms)}</dd></div>
					<div><dt>Policy and scope</dt><dd class="text-sc-ink">{plan.policy.revision} · {plan.policy.scope.wallet} · {plan.profiles.length} profiles</dd></div>
					<div><dt>Coverage</dt><dd class="text-sc-ink">{plan.expected_scans.length} scans · {plan.standards.comparisons} comparisons</dd></div>
					<div><dt>Minimum daily improvement</dt><dd class="text-sc-ink">{usd(plan.standards.min_daily_gain_usd)} after {usd(plan.standards.operating_cost_usd_per_day)} daily costs</dd></div>
					<div><dt>Missed quantity and markout</dt><dd class="text-sc-ink">{plan.standards.horizon_after_decision_ms} ms after decision · {plan.standards.markout_after_arrival_ms} ms after arrival · Up to {plan.standards.benchmark_tolerance_ms} ms late</dd></div>
					<div><dt>Fees and stress test</dt><dd class="text-sc-ink">{plan.fee_bps} and {plan.adverse_fee_bps} basis points</dd></div>
				</dl>
				<p>Registration creates a permanent local research record. It cannot change live settings or start a job.</p>
				{#if saved}
					<p role="status" class="font-medium text-sc-ink">Plan saved · {saved.slice(0, 12)}</p>
				{:else}
					<button class={button + ' justify-self-start'} disabled={busy} on:click={submit}>Register simulation plan</button>
				{/if}
			</div>
		{/if}
		<p>After the window ends, use Import a local simulation. Choose prospective data with the same plan and schedule. The first matching input is fixed, including cancelled and failed runs. A revised input stays exploratory.</p>
		{#if problem}<p role="alert" class="text-amber-300">{problem}</p>{/if}
		{#if trials}
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h4 class="font-semibold text-sc-ink">Registered locally · {trials.length}{trials.length === 50 ? ' most recent' : ''}</h4>
				<button class="min-h-8 text-sc-accent hover:underline" on:click={() => { problem = ''; void refresh(); }}>Refresh plans</button>
			</div>
			<div class="max-h-56 overflow-y-auto">
				{#each trials as trial (trial.trial_id)}
					<div class="grid items-center gap-1 border-t border-sc-line py-2 sm:grid-cols-[minmax(0,1fr)_auto_auto] sm:gap-4">
						<div>
							<p class="font-medium text-sc-ink">{label(trial.candidate)} vs {label(trial.benchmark)} · {trial.trial_id.slice(0,12)}</p>
							<p>Registered {utcStamp(trial.registered_ms)} · Ends {utcStamp(trial.end_ms)}</p>
						</div>
						{#if trial.run_id}
							<a href={viewLink('replay', {run: trial.run_id})} class="inline-flex min-h-9 items-center text-sc-accent underline">View result</a>
						{:else}<span>{trial.input_id ? 'Input fixed · No published result' : 'Awaiting data'}</span>{/if}
						<button class="min-h-9 text-left text-sc-accent hover:underline" on:click={() => download(trial.trial_id)}>Download plan</button>
					</div>
				{:else}
					<p>No registered comparisons.</p>
				{/each}
			</div>
		{/if}
	</div>
</details>
