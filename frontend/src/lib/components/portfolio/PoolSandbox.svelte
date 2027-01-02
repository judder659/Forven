<script lang="ts">
	import { onDestroy } from 'svelte';
	import { changeSandbox, previewPool, type Action, type Band, type Change, type Draft,
		type PoolSnapshot, type Preset, type Preview } from '$lib/api/pool';
	import { portfolioError } from '$lib/api/portfolio';
	import { usd, stamp } from './display';
	import { matches, outcome, pct } from './poolDisplay';
	import PoolDecision from './PoolDecision.svelte';

	export let data: PoolSnapshot;
	export let committed: (message: string, revision: number) => void;
	const bands: [Band,string][] = [['fast','12 or more'],['regular','3 to under 12'],['slow','Under 3']];
	const presets: Preset[] = ['balanced','faster','stricter'];
	let equity = 1000;
	let share = 20;
	let side: 'long' | 'short' = 'long';
	let policy = structuredClone(data.policy);
	let requested: 'calculate' | 'publish' | 'rollback' = 'calculate';
	export let preview: Preview | null = null;
	let draft: Draft | null = null;
	let timer: ReturnType<typeof setTimeout>;
	let serial = 0;
	let busy = false;
	let error = '';
	let confirmation: Change | null = null;

	function clear() {
		serial++;
		clearTimeout(timer);
		preview = draft = confirmation = null;
		busy = false;
		error = '';
	}
	onDestroy(clear);

	async function calculate(action: typeof requested = 'calculate') {
		clear();
		const ticket = serial;
		if (!(equity >= .01 && equity <= 100000000 && share > 0 && share <= 100)) {
			error = 'Enter a positive balance and a percentage up to 100.';
			return;
		}
		requested = action;
		const scenario = {equity: String(equity), fraction: (share/100).toFixed(8), side};
		const payload: Draft = {scope_id:data.scope_id, scenario};
		if (action==='publish') payload.policy=structuredClone(policy);
		if (action==='rollback' && data.rollback) {
			payload.policy = data.rollback.policy;
			payload.limits = data.rollback.limits;
		}
		busy = true;
		try {
			const result = await previewPool(payload);
			if (ticket !== serial) return;
			if (!matches(result, payload, data, Date.now())) throw Error('Invalid preview');
			preview = result;
			draft = payload;
			timer = setTimeout(() => {
				clear();
				error = 'This preview expired. Recalculate to check the current version.';
			}, Math.max(0,result.expires_ms-Date.now()));
		} catch (err) {
			if (ticket===serial) error = portfolioError(err);
		} finally {
			if (ticket===serial) busy = false;
		}
	}

	function prepare(action: Action) {
		if (!draft || !preview || !matches(preview,draft,data,Date.now())) return;
		confirmation = {request_id:crypto.randomUUID(),draft,expected_revision:preview.revision,
			preview_digest:preview.digest,preview_ms:preview.effective_ms,confirm:'SIMULATION_ONLY',action};
	}

	async function confirm() {
		if (!confirmation || !preview || !draft || busy || !matches(preview,draft,data,Date.now())) return;
		const ticket = serial;
		const cmd = confirmation;
		busy=true;
		try {
			const reply = await changeSandbox(cmd);
			if (ticket!==serial) return;
			if (reply.network!=='simulation' || reply.activation_allowed!==false || reply.scope_id!==data.scope_id ||
				reply.action!==cmd.action || reply.request_id!==cmd.request_id || reply.version!==data.revision+1)
				throw Error('Invalid receipt');
			clear();
			const message = reply.normal_example ? 'Normal-size example recorded at '+usd(reply.normal_example.notional)+'. No order was sent.'
				: 'Sandbox settings saved as revision '+reply.version+'. Existing paper reviews and live settings are unchanged.';
			committed(message, reply.version);
		} catch (err) {
			if (ticket===serial) error=portfolioError(err);
		} finally {
			if (ticket===serial) busy=false;
		}
	}
</script>

<section class="grid min-w-0 gap-4" aria-label="Paper sizing sandbox" data-testid="pool-sandbox">
	<div>
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h3 class="text-base font-semibold text-sc-ink">What fits this balance?</h3>
			<span class="rounded border border-sc-line2 bg-sc-panel2 px-2 py-1 text-xs font-medium">Simulation only · Revision {data.revision}</span>
		</div>
		<p class="mt-1">Example BTC order at $100,000 with a 5% stop and 1× leverage. These calculations cannot place an order.</p>
	</div>
	<form class="grid min-w-0 gap-3" on:submit|preventDefault={() => calculate()}>
		<div class="flex flex-wrap gap-2">
			{#each [[20,20],[250,10.4],[1000,20],[2000,20],[10000,20]] as example}
				<button type="button" class="terminal-button min-h-9" on:click={() => {equity=example[0];share=example[1];side='long';void calculate();}}>
					{usd(example[0]).replace('.00','')}{example[0]===250 ? ' · Small trial' : ''}
				</button>
			{/each}
		</div>
		<div class="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 lg:grid-cols-4">
			<label>Balance (USD)<input class="terminal-input mt-1 min-h-10" type="number" bind:value={equity} min="0.01" max="100000000" step="0.01" required on:input={clear}/></label>
			<label>Order as % of basis<input class="terminal-input mt-1 min-h-10" type="number" bind:value={share} min="0.0001" max="100" step="0.0001" required on:input={clear}/></label>
			<label>Direction<select class="terminal-select mt-1 min-h-10" bind:value={side} on:change={clear}><option value="long">Long</option><option value="short">Short</option></select></label>
			<button class="min-h-10 rounded-md bg-sc-accent px-3 text-sm font-semibold text-slate-950 disabled:opacity-50" disabled={busy}>{busy && !confirmation ? 'Calculating…' : 'Check size'}</button>
		</div>
	</form>
	{#if preview}
		{@const result = preview.after}
		<div class="grid min-w-0 gap-3 rounded-md border border-sc-line2 bg-sc-panel2 p-3">
			<header aria-live="polite">
				<h4 class="text-[15px] font-semibold text-sc-ink">{outcome(result.decision)}</h4>
				<p>{usd(result.equity)} equity · {usd(result.basis)} sizing basis × {pct(draft?.scenario.fraction ?? '')} = {usd(result.unrounded_notional)} before lot rounding</p>
			</header>
			<PoolDecision decision={result.decision} />
			{#if result.basis_after_ten === result.basis}
				<p>Adding $10 would leave the sizing basis at {usd(result.basis)}.</p>
			{/if}
			{#if result.trial_equity}
				<p>With these prices and limits, the first reduced order fits at {usd(result.trial_equity)} in equity. Recheck after any price or rule change.</p>
			{/if}
			{#if requested!=='calculate'}
				<h4 class="font-semibold text-sc-ink">Paper requirements · Current → Proposed</h4>
				{#each bands as [band]}
					<p class="capitalize">{band} · {data.policy[band].trips} trades / {data.policy[band].days} days → {preview.policy[band].trips} trades / {preview.policy[band].days} days</p>
				{/each}
				<p>Verified cycles {data.policy.required_cycles} → {preview.policy.required_cycles} · Cost coverage {data.policy.cost_multiple}× → {preview.policy.cost_multiple}×</p>
				{#if !confirmation}
					<button class="terminal-button min-h-10" on:click={() => prepare(requested==='publish'?'publish':'rollback')}>Review {requested==='publish'?'sandbox changes':'sandbox rollback'}</button>
				{/if}
			{:else if result.exception_possible && !confirmation}
				<p class="text-amber-300">Normal size skips the reduced trial. Real-money use would require full evidence and explicit, expiring approval for that strategy.</p>
				<div class="flex flex-wrap gap-2">
					<button class="terminal-button min-h-10" on:click={clear}>Keep in paper</button>
					<button class="terminal-button min-h-10" on:click={() => prepare('normal_example')}>Review normal size once</button>
				</div>
			{/if}
			{#if confirmation}
				<div class="grid gap-2 rounded border border-amber-500/50 p-3" role="group" aria-label="Confirm simulation">
					<p>Confirm {confirmation.action==='normal_example' ? 'one normal-size example at '+usd(result.decision.fit.normal?.notional) : 'these sandbox settings'} for revision {preview.revision}. This changes simulation records only.</p>
					<div class="flex flex-wrap gap-2">
						<button class="terminal-button min-h-10" disabled={busy} on:click={() => confirmation=null}>Cancel</button>
						<button class="terminal-button min-h-10" disabled={busy} on:click={confirm}>Confirm simulation only</button>
					</div>
				</div>
			{/if}
			<span class="text-xs">Preview expires {stamp(preview.expires_ms)}</span>
		</div>
	{/if}
	{#if busy}<p role="status">Checking the current settings…</p>{/if}
	{#if error}<p role="alert" class="text-amber-300">{error}</p>{/if}
	<details class="min-w-0 border-t border-sc-line pt-3">
		<summary class="cursor-pointer font-medium text-sc-accent">Tune paper requirements · {data.policy.version}</summary>
		<form class="mt-3 grid gap-3" on:submit|preventDefault={() => calculate('publish')}>
			<p>Each pace requires both completed trades and verified monitoring days. Existing review windows stay frozen. The active live gates still apply.</p>
			<div class="flex flex-wrap gap-2">
				{#each presets as preset}
					<button type="button" class="terminal-button min-h-9 capitalize" aria-pressed={policy.version===preset}
						on:click={() => {clear();policy=structuredClone(data.presets[preset]);}}>{preset}</button>
				{/each}
			</div>
			{#each bands as [band, pace]}
				<div class="grid min-w-0 grid-cols-2 items-end gap-2 sm:grid-cols-3">
					<div class="col-span-2 sm:col-span-1"><strong class="capitalize text-sc-ink">{band}</strong><br/>{pace} trades/month</div>
					<label>Closes<input class="terminal-input" aria-label={band+' closes'} type="number" min="1" max="1000" step="1" required
						bind:value={policy[band].trips} on:input={() => {clear();policy.version='custom';}}/></label>
					<label>Days<input class="terminal-input" aria-label={band+' days'} type="number" min="1" max="1000" step="1" required
						bind:value={policy[band].days} on:input={() => {clear();policy.version='custom';}}/></label>
				</div>
			{/each}
			<label>Verified trial cycles (1–5)<input class="terminal-input" type="number" required min="1" max="5" step="1"
				bind:value={policy.required_cycles} on:input={() => {clear();policy.version='custom';}}/></label>
			<div class="flex flex-wrap gap-2">
				<button class="terminal-button min-h-10" disabled={busy}>Preview paper settings</button>
				{#if data.rollback}<button class="terminal-button min-h-10" type="button" disabled={busy} on:click={() => calculate('rollback')}>Preview previous settings</button>{/if}
			</div>
		</form>
	</details>
</section>
