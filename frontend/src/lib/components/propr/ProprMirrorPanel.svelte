<script lang="ts">
	import { tickProprMirror, updateProprMirror, type ProprMirror, type ProprScorecard, type ProprStatus } from '$lib/api/propr';
	import ConfirmDialog, { type ConfirmDialogSpec } from '$lib/components/ConfirmDialog.svelte';
	import { fmtPrice, fmtR, fmtUsd, fmtWhen, signedUsd, timestamp, toneOf } from './format';

	export let mirror: ProprMirror;
	export let status: ProprStatus;
	export let stale: boolean;
	export let scorecard: ProprScorecard | null;
	export let pending: boolean;
	export let cardStale: boolean;
	export let refresh: () => void;
	export let dirty = false;
	export let notice = '';

	type Change = Parameters<typeof updateProprMirror>[0] | 'tick';
	type Review = { spec: ConfirmDialogSpec; change: Change; snapshot: ProprMirror; account?: string };
	let review: Review | null = null;
	let filter = '';
	let limit = 40;
	let recentLimit = 20;
	let baseline = '';
	let selected = new Set<string>();
	let busy = false;
	let pickedOnly = false;

	$: trackMode = mirror.mode === 'track_record';
	$: signature = JSON.stringify([mirror.mode, Object.entries(mirror.strategies).sort()]);
	$: if (!dirty && baseline !== signature) resetDraft(mirror, signature);
	$: conflict = dirty && baseline !== signature;
	$: if (review && !busy && (review.snapshot !== mirror || review.account !== status.account_id || stale)) {
		review = null;
		notice = 'The account or mirror was refreshed. Review the latest details before confirming.';
	}
	$: list = mirror.candidates.filter(c => (!pickedOnly || selected.has(c.id)) &&
		[c.id, c.name, c.timeframe, c.stage].join(' ').toLowerCase().includes(filter.trim().toLowerCase()));
	$: missing = selectedOutsideList(mirror.candidates, selected);
	$: records = (scorecard?.track_record?.strategies ?? []).filter(r =>
		[r.strategy_id, r.stage, r.verdict].join(' ').toLowerCase().includes(filter.trim().toLowerCase()));
	$: inactive = !trackMode && !cardStale && !pending ? (scorecard?.inactive_roster ?? []).filter(id => Object.hasOwn(mirror.strategies, id)) : [];
	$: canOpen = !stale && status.connected && status.account_id && status.orders_allowed === true && !mirror.halt?.halted;
	$: ledger = Object.entries(mirror.state ?? {}).map(([id, st]) => {
		const at = st.closed_at ?? st.opened_at ?? st.submitted_at ?? st.recorded_at;
		const { entry_price: entry, exit_price: exit, quantity } = st;
		const pnl = st.status === 'closed' && entry && exit && entry > 0 && exit > 0 && quantity && quantity > 0 &&
			(st.direction === 'long' || st.direction === 'short') ? (exit - entry) * quantity * (st.direction === 'long' ? 1 : -1) : null;
		return { id, st, at, when: timestamp(at) || 0, pnl };
	}).sort((a, b) => b.when - a.when);
	$: recent = ledgerSummary(ledger);
	function ledgerSummary(rows: { st: { status: string }; pnl: number | null }[]) {
		const counts = new Map<string, number>();
		let pnl: number | null = null;
		for (const row of rows) {
			counts.set(row.st.status, (counts.get(row.st.status) || 0) + 1);
			if (row.pnl !== null) pnl = (pnl ?? 0) + row.pnl;
		}
		return { counts, pnl };
	}
	function selectedOutsideList(options: ProprMirror['candidates'], draft: Set<string>) {
		const ids = new Set(options.map(c => c.id));
		return [...draft].filter(id => !ids.has(id));
	}
	function resetDraft(data: ProprMirror, key: string) {
		baseline = key;
		selected = new Set(Object.keys(data.strategies));
		dirty = false;
	}
	function toggle(id: string) {
		selected = new Set(selected);
		if (selected.has(id)) selected.delete(id);
		else selected.add(id);
		dirty = selected.size !== Object.keys(mirror.strategies).length || [...selected].some(k => !Object.hasOwn(mirror.strategies, k));
	}
	function ask(change: Change, title: string, warn: string, cta: string) {
		if (stale || busy || conflict) return;
		const after = change !== 'tick' ? change.strategies?.length : undefined;
		const rows: [string, string][] = [
			['Propr account', status.account_type || 'Unverified'],
			['Current roster', String(Object.keys(mirror.strategies).length)],
		];
		if (after !== undefined) {
			rows.push(['New roster', String(after)]);
			const slice = mirror.capital_slice;
			if (after && slice?.risk_usd_per_trade && slice.roster_size) {
				rows.push(['Estimated risk per trade', fmtUsd(slice.risk_usd_per_trade * slice.roster_size / after)]);
			}
		}
		review = { change, snapshot: mirror, account: status.account_id, spec: { title, warn, rows, cta, danger: true } };
	}
	async function commit() {
		if (!review || stale || busy || conflict || review.snapshot !== mirror || review.account !== status.account_id) return;
		const change = review.change;
		if ((change === 'tick' || change.enabled) && !canOpen) return;
		busy = true;
		notice = '';
		try {
			const result = change === 'tick' ? await tickProprMirror() : await updateProprMirror(change);
			if (!result.ok) throw new Error();
			notice = change === 'tick' ? 'Mirror check finished. Review recent activity for each order outcome.'
				: 'Mirror settings saved. Check the refreshed roster and position size.';
			dirty = false;
			refresh();
		} catch {
			notice = 'The change could not be confirmed. Refresh the mirror and check activity before trying again.';
		} finally {
			busy = false;
			review = null;
		}
	}
</script>

<section class="terminal-card grid min-w-0 gap-4 p-3 text-[13px] text-sc-ink2 sm:p-4">
	<div class="flex flex-wrap items-start justify-between gap-3">
		<div class="min-w-0 flex-1 basis-72 space-y-1">
			<h2 class="text-sm font-semibold text-sc-ink">Strategy mirror</h2>
			<p>Copy eligible new trades to your Propr account. Each strategy gets an equal share of the balance.
				{#if mirror.capital_slice?.risk_pct}The risk per trade is {mirror.capital_slice.risk_pct}% of that share.{/if}</p>
		</div>
		<div class="flex flex-wrap gap-2">
			<button class="terminal-button" disabled={stale || busy || dirty || (!mirror.enabled && !canOpen)}
				on:click={() => mirror.enabled
					? ask({enabled:false}, 'Disable the Propr mirror?', 'New trades will stop copying. Review open positions and protective orders at Propr.', 'Disable mirror')
					: ask({enabled:true}, 'Enable the Propr mirror?', 'New trades on the selected roster can place orders on this Propr account.', 'Enable mirror')}>
				{mirror.enabled ? 'Disable mirror' : 'Enable mirror'}
			</button>
			<button class="terminal-button" disabled={!mirror.enabled || !canOpen || busy || dirty}
				on:click={() => ask('tick', 'Run the mirror now?', 'This checks the roster immediately and can submit orders to Propr.', 'Run now')}>Run now</button>
		</div>
	</div>
	{#if !canOpen}
		<p class="text-xs text-sc-ink3">New mirror activity requires a verified account and permission to open positions. Check Connection and the challenge limits.</p>
	{/if}
	<div class="flex flex-wrap items-center gap-2">
		{#each ['manual', 'track_record'] as mode}
			<button class="terminal-button" aria-pressed={(mirror.mode ?? 'manual') === mode}
				disabled={stale || busy || dirty}
				on:click={() => {
					if ((mirror.mode ?? 'manual') !== mode) ask({mode: mode === 'manual' ? 'manual' : 'track_record'},
						'Change the mirror roster mode?', mode === 'manual' ? 'You will choose which strategies to follow. Future automatic roster changes will stop.'
						: 'Forven will rebuild the roster using forward evidence. This can change position sizes and which new trades are copied.', 'Change mode');
				}}>{mode === 'manual' ? 'Manual picks' : 'Track record'}</button>
		{/each}
		<span class="text-xs text-sc-ink3">{trackMode ? 'Paper strategies need live evidence and held-back checks. Live strategies remain subject to forward performance.' : 'Only trades opened after a strategy joins are eligible.'}</span>
	</div>
	{#if inactive.length}
		<div class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 p-3">
			<span class="min-w-0 flex-1 basis-56">{inactive.length} inactive roster members still share capital. Removing them increases the allocation for remaining strategies.</span>
			<button class="terminal-button" disabled={busy || stale || dirty}
				on:click={() => ask({ strategies: Object.keys(mirror.strategies).filter(id => !inactive.includes(id)) },
					'Remove inactive strategies?', 'Review the updated risk for remaining strategies. Removing ' + inactive.join(', '), 'Remove inactive')}>Review removals</button>
		</div>
	{/if}
	<div class="grid min-w-0 gap-4 xl:grid-cols-2">
		<div class="min-w-0 space-y-2">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h3 class="font-semibold text-sc-ink">{trackMode ? 'Forward records' : 'Strategies'} · {trackMode ? Object.keys(mirror.strategies).length : selected.size} selected</h3>
				{#if !trackMode}<label class="flex items-center gap-2 text-xs"><input type="checkbox" bind:checked={pickedOnly} /> Selected only</label>{/if}
			</div>
			<input type="search" class="terminal-input" aria-label="Find roster strategies" placeholder={trackMode ? 'Search ID, stage or verdict' : 'Search strategy, stage or timeframe'} bind:value={filter} on:input={() => limit = 40} />
			{#if trackMode}
				{#if pending || !scorecard?.track_record?.included}
					<p class="py-2 text-sc-ink3" role="status">{!status.api_key_configured ? 'Connect a Propr account to view forward records.' : cardStale ? 'Forward records are unavailable. Retry performance.' : 'Checking forward records…'}</p>
				{:else}
					<div class="list">
						{#each records.slice(0, limit) as r (r.strategy_id)}
							<div class="flex flex-wrap items-center gap-2 px-3 py-2">
								<span class="font-medium text-sc-ink">{r.strategy_id}</span>
								<span class="text-xs text-sc-ink3">{r.stage.replaceAll('_', ' ')}</span>
								<span class={r.verdict === 'qualified' ? 'text-emerald-400' : r.verdict === 'benched' ? 'text-red-400' : 'text-sc-ink3'}>{r.verdict}</span>
								<span class="ml-auto text-xs">{r.trades} measured · {r.wins} won · {fmtR(r.mean_r)} avg</span>
							</div>
						{:else}<p class="p-4 text-sc-ink3">No records match.</p>{/each}
					</div>
				{/if}
			{:else}
				<div class="list">
					{#each list.slice(0, limit) as c (c.id)}
						<label class="flex cursor-pointer items-center gap-2 px-3 py-2 hover:bg-sc-panel2">
							<input type="checkbox" disabled={busy || stale || conflict} checked={selected.has(c.id)} on:change={() => toggle(c.id)} />
							<span class="min-w-0 flex-1"><span class="block truncate text-sc-ink" title={c.name}>{c.name || c.id}</span><small>{c.id} · {c.timeframe || '—'}</small></span>
							<span class="text-xs text-sc-ink3">{c.stage.replaceAll('_', ' ')}</span>
						</label>
					{:else}<p class="p-4 text-sc-ink3">No matching strategies. Try a different filter.</p>{/each}
				</div>
				{#if missing.length}<p class="text-xs text-amber-400">Still selected outside the available list · {missing.join(', ')}</p>{/if}
			{/if}
			{#if (trackMode ? records.length : list.length) > limit}<button class="terminal-button" on:click={() => limit += 40}>Show more strategies</button>{/if}
			{#if dirty}
				{#if conflict}<p role="alert" class="text-amber-400">The saved roster changed. Discard your draft to review the new selection.</p>{/if}
				<div class="flex gap-2">
					<button class="terminal-button-primary" disabled={busy || stale || conflict}
						on:click={() => ask({strategies: [...selected]}, 'Save this roster?', 'Each member receives an equal share. Changing the roster can change the amount at risk on each trade.', 'Save roster')}>Review roster ({selected.size})</button>
					<button class="terminal-button" disabled={busy} on:click={() => resetDraft(mirror, signature)}>Discard edits</button>
				</div>
			{/if}
		</div>
		<div class="min-w-0 space-y-2">
			<h3 class="font-semibold text-sc-ink">Recent mirror activity</h3>
			<p class="text-xs text-sc-ink3">Open copies and the last seven days of completed activity</p>
			<div class="flex flex-wrap gap-x-3 text-xs text-sc-ink2">
				{#each [...recent.counts] as [name,count]}<span>{count} {name.replaceAll('_',' ')}</span>{/each}
				{#if recent.pnl !== null}<span class={toneOf(recent.pnl)}>{signedUsd(recent.pnl)} before fees</span>{/if}
			</div>
			<div class="list">
				{#each ledger.slice(0, recentLimit) as {id,st,at,pnl} (id)}
					<div class="grid gap-1 px-3 py-2 text-xs">
						<div class="flex flex-wrap gap-x-2">
							<strong class="text-sc-ink">{st.asset} {st.direction ?? ''}</strong>
							<span>{st.status.replaceAll('_',' ')}</span>
							<span>{st.strategy} · {st.source_execution_type || '—'}</span>
							{#if pnl !== null}<span class={toneOf(pnl)}>{signedUsd(pnl)}</span>{/if}
							<span class="ml-auto text-sc-ink3">{fmtWhen(at)}</span>
						</div>
						<div class="flex flex-wrap gap-2 text-sc-ink3">
							{#if st.quantity}<span>{st.quantity} {st.asset}</span>{/if}
							{#if st.entry_price}<span>Entry {fmtPrice(st.entry_price)}{st.exit_price ? ' → ' + fmtPrice(st.exit_price) : ''}</span>{/if}
							{#if st.risk_usd}<span>Risk {fmtUsd(st.risk_usd)}</span>{/if}
							{#if st.retry_signal_gated}<span>Retry eligible while signal is active</span>{/if}
						</div>
						{#if st.reason}<span>{st.reason}</span>{/if}
					</div>
				{:else}<p class="p-4 text-sc-ink3">No mirror activity yet. New eligible trades will appear here.</p>{/each}
			</div>
			{#if ledger.length > recentLimit}<button class="terminal-button" on:click={() => recentLimit += 20}>Show older activity</button>{/if}
		</div>
	</div>
</section>
{#if review}
	<ConfirmDialog spec={review.spec} {busy} on:confirm={commit} on:cancel={() => review = null} />
{/if}

<style lang="postcss">
	.list { @apply max-h-96 overflow-auto rounded-md border border-sc-line divide-y divide-sc-line; }
	button[aria-pressed="true"] { @apply border-sc-accent bg-sc-raise text-sc-accent; }
</style>
