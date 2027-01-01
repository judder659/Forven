<script lang="ts">
	/** Why a strategy did or didn't trade: its signal, scanning, regime, gates, room, ceiling, refusals. */
	import { createEventDispatcher } from 'svelte';
	import type { ForvenDashboardResponse, ForvenRiskStatus } from '$lib/api';
	import type { LiveFleet } from '$lib/api/dashboard';
	import type { DeskMode, JournalEvent } from '$lib/api/desk';
	import { describeRefusal, humanRegime } from '$lib/utils/tradingDesk/describe';
	import { ago, cap1, fmtDateTime, fmtDay, fmtNum, fmtPct, fmtTime, fmtUsd, lastBarClose, num, parseTs } from '$lib/utils/tradingDesk/format';
	import { accountPolicy, blockingGates } from '$lib/utils/tradingDesk/gates';
	import { paperSameBarWaitAt, type DeskRow } from '$lib/utils/tradingDesk/rows';
	import StrategyAllocation from '$lib/components/portfolio/StrategyAllocation.svelte';
	import ExecutionCheckPanel from '$lib/components/strategy/ExecutionCheckPanel.svelte';
	import type { ExecutionCheck } from '$lib/api/executionCheck';

	export let mode: DeskMode;
	export let readOnly = false;
	export let row: DeskRow;
	export let dashboard: ForvenDashboardResponse | null = null;
	export let risk: ForvenRiskStatus | null = null;
	export let fleet: LiveFleet | null = null;
	export let refusals: JournalEvent[] = [];
	export let journalNote = 'Checking journal…';
	export let canRetry = false;
	export let now = Date.now();

	const dispatch = createEventDispatcher<{ retry: void }>();

	type Tone = 'ok' | 'caution' | 'fail' | 'info';
	interface Item { tone: Tone; title: string; body: string; list?: Array<{ when: string; text: string }> }

	const HIDDEN_INDICATORS = new Set(['price', 'live_price', 'entry_signal', 'exit_signal']);

	$: recentRefusals = refusals.filter((event) => event.kind === 'entry_refused' || event.kind === 'exit_refused');
	$: sessionBlocked = row.session.status === 'blocked' && Boolean(row.session.blocked_reason);
	// A fix clears the check at once; the session's own flag waits for the scanner's next pass.
	let fixedFor: string | null = null;
	$: checkKey = JSON.stringify([row.sid, row.session.status, row.session.blocked_reason, row.session.paper_revalidation?.updated_at, row.session.paper_revalidation?.action]);
	$: if (fixedFor && fixedFor !== checkKey) fixedFor = null;
	function onChecked(event: CustomEvent<ExecutionCheck>): void {
		if (event.detail.strategy_id === row.sid && event.detail.executable) fixedFor = checkKey;
	}
	$: items = buildItems(mode, row, dashboard, risk, fleet, recentRefusals, now, readOnly, journalNote);

	function buildItems(
		mode: DeskMode,
		row: DeskRow,
		dashboard: ForvenDashboardResponse | null,
		risk: ForvenRiskStatus | null,
		fleet: LiveFleet | null,
		recentRefusals: JournalEvent[],
		now: number,
		readOnly: boolean,
		journalNote: string
	): Item[] {
		const session = row.session;
		const indicators = session.indicators ?? {};
		const entrySignal = num(indicators.entry_signal?.value);
		const exitSignal = num(indicators.exit_signal?.value);
		const extras = Object.entries(indicators).filter(([key]) => !HIDDEN_INDICATORS.has(key));
		const pending = session.pending_signals ?? [];
		const sides = session.trade_mode === 'short_only' ? ['short'] : session.trade_mode === 'long_only' ? ['long'] : ['long', 'short'];
		const gate = risk?.regime_gate ?? null;
		const stance = gate?.stances?.find((entry) => entry.asset === row.asset) ?? null;
		const blocking = blockingGates(dashboard);
		const refusalCount = recentRefusals.reduce((sum, event) => sum + (event.count ?? 1), 0);
		const weekRefusals = recentRefusals.filter((event) => !event.recovered && now - Date.parse(event.at) < 7 * 86_400_000);
		const list: Item[] = [];
		if (entrySignal === null && !pending.length) {
			list.push({ tone: 'info', title: 'Entry signal unavailable', body: 'No reading was reported for the last closed bar.' });
		} else list.push({
			tone: pending.length || (entrySignal ?? 0) > 0 ? 'caution' : 'info',
			title: (entrySignal ?? 0) > 0 ? 'Entry signal on the last closed bar' : pending.length ? 'A signal is getting close' : 'No entry signal on the last closed bar',
			body: `The ${row.timeframe} bar that closed at ${fmtTime(lastBarClose(row.timeframe, now))} read entry ${fmtNum(entrySignal, 0)} · exit ${fmtNum(exitSignal, 0)}.${pending.length ? '' : ' The strategy reports no condition close to triggering.'}${
				pending.length ? ` ${pending.map((signal) => `${signal.description}: ${fmtNum(signal.current_value)} → ${fmtNum(signal.trigger_value)} (${fmtPct(signal.distance_pct, 1, false)} away)`).join('; ')}.` : ''
			}${extras.length ? ` Values now: ${extras.map(([key, value]) => `${key.replace(/_/g, ' ')} ${fmtNum(value?.value, Math.abs(num(value?.value) ?? 0) >= 1000 ? 1 : 2)}`).join(' · ')}.` : ''}`,
		});
		const scanAt = parseTs(row.fleet?.last_scan?.at);
		const threshold = num(fleet?.stale_after_seconds);
		const verified = scanAt !== null && scanAt <= now && threshold !== null && threshold > 0;
		const overdue = row.state === 'stale' || (verified && now - scanAt > threshold * 1000);
		const waitCheckedAt = paperSameBarWaitAt(mode, row, fleet, now);
		list.push(waitCheckedAt !== null ? {
			tone: row.state === 'blocked' ? 'info' : 'ok',
			title: 'Waiting for the next candle at last check',
			body: `Last evaluated ${fmtDateTime(scanAt)}. Scanner confirmed the wait ${fmtDateTime(waitCheckedAt)}.${row.state === 'blocked' ? ' The entry hold still applies.' : ''}`,
		} : {
			tone: !verified ? 'caution' : overdue ? 'fail' : 'ok',
			title: !verified ? 'Scanner schedule unverified' : overdue ? 'Scanner check overdue' : 'Evaluated on schedule',
			body: scanAt === null ? 'No scanner check recorded yet.' : `Last scanner check ${ago(scanAt, now)}.${verified ? ` Marked stale after ${Math.round(threshold / 60)} minutes without a check.` : ''}`,
		});
		if (stance && gate) {
			const minConf = num(gate.min_confidence);
			const confidence = num(stance.confidence);
			if (minConf === null || confidence === null || !stance.regime) {
				list.push({ tone: 'caution', title: `${row.asset} regime check incomplete`, body: 'The regime, confidence or threshold is unavailable.' });
			} else {
				const listedLong = gate.block_long?.includes(String(stance.regime)) && sides.includes('long');
				const listedShort = gate.block_short?.includes(String(stance.regime)) && sides.includes('short');
				const listed = listedLong ? 'long' : listedShort ? 'short' : null;
				const acts = Boolean(listed) && confidence >= minConf;
				list.push({
					tone: gate.mode === 'enforce' && acts ? 'fail' : 'ok',
					title: `${row.asset} is ${humanRegime(stance.regime)}`,
					body: `${fmtPct(confidence * 100, 0, false)} confidence, since ${fmtDateTime(stance.since)}. The regime gate is in ${gate.mode} mode${gate.mode === 'observe' ? ': it records trades it would have blocked but never blocks' : ''}. It flags longs in ${(gate.block_long ?? []).map(humanRegime).join(' and ') || 'no regime'}${(gate.block_short ?? []).length ? ` and shorts in ${gate.block_short.map(humanRegime).join(' and ')}` : ''}.${
						listed ? (acts ? ` A ${listed} would be flagged now.` : ` ${cap1(humanRegime(stance.regime))} is on the ${listed} list, but ${fmtPct(confidence * 100, 0, false)} is under the ${fmtPct(minConf * 100, 0, false)} confidence the gate needs, so a ${listed} would not be flagged.`) : ''
					}`,
				});
			}
		}
		if (readOnly) {
			list.unshift({tone: 'info', title: 'Shared capital · Read only',
				body: 'Order submission is disabled. You can still review signals, past decisions and performance.'});
		} else if (mode === 'live') {
			const policy = accountPolicy(dashboard, risk);
			const loss = num(dashboard?.daily_risk?.pnl_pct);
			const limit = num(risk?.limits?.daily_loss_limit);
			list.push({
				tone: policy === null ? 'caution' : policy ? 'ok' : 'fail',
				title: policy === null ? 'Account checks incomplete' : policy ? 'Account gates clear' : 'Trading blocked',
				body: policy === true
					? `Daily loss ${fmtPct(loss === null ? null : Math.max(0, -loss * 100), 2, false)} of the ${fmtPct(limit === null ? null : limit * 100, 0, false)} limit.`
					: blocking.map(entry => `${entry.name}: ${entry.value}`).join(' · ') || 'Check Risk for details.',
			});
			const wallets = (fleet?.capacity?.wallets ?? []).filter((wallet) => wallet.sides.some((side) => sides.includes(side)));
			const books = risk?.portfolio_budget_live?.available === false ? {} : risk?.portfolio_budget_live?.per_book ?? {};
			const slice = risk?.portfolio_budget_live?.capital_slice?.slice_usd ?? fleet?.capacity?.slice_usd ?? null;
			const netting = Boolean(fleet?.capacity?.netting);
			list.push({
				tone: !wallets.length || wallets.some((wallet) => wallet.over_capacity !== false
					|| num(books[wallet.wallet]?.margin_usd) === null
					|| (num(books[wallet.wallet]?.limit_usd) ?? num(wallet.capacity_usd)) === null) ? 'caution' : 'ok',
				title: 'Room in the wallets it uses',
				body: `${wallets.map((wallet) => {
					const book = books[wallet.wallet];
					const cap = num(book?.limit_usd) ?? num(wallet.capacity_usd);
					const used = num(book?.margin_usd);
					const free = cap === null || used === null ? null : cap - used;
					const worstText =
						netting || wallet.worst_case_margin_usd == null || wallet.over_capacity == null
							? ''
							: ` If every ${wallet.wallet} strategy opened at once: ${fmtUsd(wallet.worst_case_margin_usd)}${wallet.over_capacity ? ', over capacity' : ', fits'}.`;
					return free === null ? `${cap1(wallet.wallet)} wallet margin unavailable.`
						: `${cap1(wallet.wallet)} wallet · ${fmtUsd(free)} margin free of ${fmtUsd(cap)}.${worstText}`;
				}).join(' ')}${netting ? ' Shared coins is on: entries draw on live slots.' : ''}${slice ? ` Each order is sized from ${netting ? 'one slot' : 'a slice'} (${fmtUsd(slice)}).` : ''}` || 'Wallet figures are not available yet.',
			});
			const ceiling = num(session.live_notional_ceiling_usd);
			const issue = session.ceiling_error || risk?.portfolio_budget_live?.ceiling_error;
			list.push({
				tone: !issue && ceiling !== null ? 'ok' : 'caution',
				title: issue ? 'Position caps unavailable' : ceiling !== null ? `Ceiling ${fmtUsd(ceiling)}` : 'System sizing',
				body: issue || (ceiling !== null ? 'Automatic sizing uses the lower of the cap and system allocation. Orders must still pass all account checks.'
					: 'The system divides available capital across live strategies. Set a tighter cap in Details.'),
			});
		} else {
			list.push({
				tone: 'ok',
				title: 'Paper ignores account halts',
				body: `The live account kill switch does not pause paper trading. Paper entries still require the strategy to be running and use its own book (${fmtUsd(session.capital)} now).`,
			});
		}
		list.push({
			tone: journalNote || weekRefusals.length ? 'caution' : 'ok',
			title: journalNote ? 'Refusal history unverified' : recentRefusals.length ? `${refusalCount} refusal${refusalCount === 1 ? '' : 's'} in the last 30 days` : 'No refusals in the last 30 days',
			body: journalNote,
			list: recentRefusals.slice(0, 8).map((event) => ({
				when: fmtDay(event.first_at ?? event.at),
				text: `${event.kind === 'entry_refused' ? 'Entry' : 'Exit'} ×${event.count ?? 1}: ${describeRefusal(event.reason).short}${event.kind === 'exit_refused' ? (event.positioned ? ' · position open' : ' · while flat') : ''}${event.recovered ? ' · recovered' : ''}`,
			})),
		});
		return list;
	}

	const MARK: Record<Tone, string> = {
		ok: 'bg-[#3cc48f]/15 text-[#3cc48f]',
		caution: 'bg-[#e7b24a]/15 text-[#e7b24a]',
		fail: 'bg-[#e5574f]/15 text-[#e5574f]',
		info: 'bg-sc-raise text-sc-ink2',
	};
	const GLYPH: Record<Tone, string> = { ok: '✓', caution: '!', fail: '!', info: 'i' };
</script>

{#if mode === 'live' && !readOnly}{#key row.sid}<StrategyAllocation strategyId={row.sid} />{/key}{/if}
{#if sessionBlocked && !readOnly}
	<div class="mb-2 grid gap-2">
		<ExecutionCheckPanel
			strategyId={row.sid}
			refreshKey={checkKey}
			forgeHref={`/lab/strategy/${encodeURIComponent(row.sid)}`}
			on:changed={onChecked}
		/>
		{#if fixedFor === checkKey}
			<p class="text-[12px] text-[#3cc48f]" data-testid="desk-why-fixed">Execution check passed. The strategy card updates after the scanner's next pass, within a few minutes.</p>
		{/if}
	</div>
{/if}
<ul class="grid" data-testid="desk-why">
	{#each items as item}
		<li class="grid grid-cols-[22px_minmax(0,1fr)] gap-2 border-b border-sc-line py-2 last:border-b-0">
			<span class={`mt-px grid h-[18px] w-[18px] place-items-center rounded-full font-plex-mono text-[11px] font-semibold ${MARK[item.tone]}`}>{GLYPH[item.tone]}</span>
			<div class="min-w-0">
				<div class="text-[13px] font-semibold text-sc-ink">{item.title}</div>
				{#if item.body}<div class="text-[12px] text-sc-ink2">{item.body}</div>{/if}
				{#if item.list && journalNote && canRetry}
					<button type="button" class="text-xs text-sc-accent underline" on:click={() => dispatch('retry')}>Retry journal</button>
				{/if}
				{#if item.list?.length}
					<ul class="mt-1 grid gap-1">
						{#each item.list as entry}
							<li class="grid grid-cols-[52px_minmax(0,1fr)] gap-2 text-[12px] text-sc-ink2"><time class="font-plex-mono text-[11px] text-sc-ink3">{entry.when}</time><span>{entry.text}</span></li>
						{/each}
					</ul>
					{#if recentRefusals.length > 8}<span class="text-[11.5px] text-sc-ink3">{recentRefusals.length - 8} more in Activity.</span>{/if}
				{/if}
			</div>
		</li>
	{/each}
</ul>
