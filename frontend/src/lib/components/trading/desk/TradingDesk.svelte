<script lang="ts">
	/**
	 * The trading desk behind /live-trades and /paper-trades. One component, two modes:
	 * live trades real money on Hyperliquid; paper trades simulated books at the live mid.
	 *
	 * Data: sessions (positions, prices, signals) every 15 s, the fleet scorecard every
	 * 30 s, fills / journal / funding and OI / scanner timing every 60 s, and the price
	 * stream continuously. A trade event from the websocket refreshes everything at once.
	 * Every order goes through a confirmation; the backend re-checks every limit.
	 */
	import { onDestroy, onMount, tick } from 'svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/stores';
	import {
		adjustPaperStopLoss,
		adjustPaperTakeProfit,
		closePaperPosition,
		flipPaperPosition,
		getForvenDashboard,
		getForvenEquityHistory,
		getForvenRisk,
		getLifecycleStrategy,
		getPaperSessions,
		listLifecycleStrategies,
		openManualPaperPosition,
		partialClosePaperPosition,
		setPaperAutoManagement,
	} from '$lib/api';
	import type {
		ForvenDashboardResponse,
		ForvenEquityHistory,
		LifecycleEvent,
		LifecycleStrategy,
		PaperTradingSession,
	} from '$lib/api';
	import { setLiveNotionalCeiling } from '$lib/api/forven';
	import { ApiOutcomeUnknownError } from '$lib/api/core';
	import { actionWarning, reconciliationWarning, type DeskAction } from '$lib/utils/tradingDesk/reconciliation';
	import { getSchedulerJobs, type LiveFleet, type SchedulerJobSummary } from '$lib/api/dashboard';
	import { getDeskFills, getFleet, getJournal, getMarketContext, type DeskFill, type DeskMode, type JournalEvent, type MarketContext } from '$lib/api/desk';
	import { forvenDashboard, forvenRisk } from '$lib/stores/forven';
	import { forvenLivePrices, forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { getProbationOverview, type ProbationOverview } from '$lib/api/probation';
	import { setPageContext } from '$lib/stores/pageContext';
	import { buildAttention, type SideTab } from '$lib/utils/tradingDesk/attention';
	import { cap1, fmtPct, fmtPx, fmtQty, fmtUsd, num, parseTs } from '$lib/utils/tradingDesk/format';
	import { exchangeLabel, liveNetwork } from '$lib/utils/liveDashboard';
	import { accountPolicy, blockingGates, deskReviewScope, exchangeEquity, orderLimits, walletMargin } from '$lib/utils/tradingDesk/gates';
	import { legAsset } from '$lib/utils/tradingDesk/position';
	import { buildRows, livePrice, sortRows, statsByStrategy, type DeskRow, type RailFilter } from '$lib/utils/tradingDesk/rows';
	import DeskAccountStrip from './DeskAccountStrip.svelte';
	import DeskArchivedPanel from './DeskArchivedPanel.svelte';
	import DeskAttention from './DeskAttention.svelte';
	import DeskBlotter, { type BlotScope, type BlotTab } from './DeskBlotter.svelte';
	import DeskChart from './DeskChart.svelte';
	import DeskConfirmDialog, { type ConfirmSpec } from './DeskConfirmDialog.svelte';
	import DeskDetailsPanel from './DeskDetailsPanel.svelte';
	import DeskExpectationPanel from './DeskExpectationPanel.svelte';
	import DeskStrategyPerformance from './DeskStrategyPerformance.svelte';
	import DeskOrderTicket, { type TicketReview } from './DeskOrderTicket.svelte';
	import DeskPositionCard, { type PositionAction } from './DeskPositionCard.svelte';
	import DeskStatusLine from './DeskStatusLine.svelte';
	import DeskStrategyRail from './DeskStrategyRail.svelte';
	import DeskWhyPanel from './DeskWhyPanel.svelte';
	import DeskProbation from '$lib/components/probation/DeskProbation.svelte';
	import DeskSlots from './DeskSlots.svelte';

	export let mode: DeskMode;

	const STORAGE_KEY = mode === 'live' ? 'forven.live.selectedSessionId' : 'forven.paper.selectedSessionId';
	const SIDE_TABS: Array<[SideTab, string]> = [['position', 'Position'], ['why', 'Why'], ['expect', 'Performance'], ['details', 'Details']];
	const BLOT_TABS: BlotTab[] = ['positions', 'orders', 'fills', 'decisions', 'performance', 'risk'];

	let sessions: PaperTradingSession[] = [];
	let fleet: LiveFleet | null = null;
	let probation: ProbationOverview | null = null;
	$: probationById = new Map((probation?.strategies ?? []).map((row) => [row.strategy_id, row]));
	let journal: JournalEvent[] = [];
	let journalDays = 30;
	let fills: DeskFill[] = [];
	let market: MarketContext | null = null;
	let jobs: SchedulerJobSummary[] = [];
	let equity: ForvenEquityHistory | null = null;
	let archived: LifecycleStrategy[] = [];
	let archivedLoaded = false;
	let archivedLoading = false;
	let archivedDetail: { strategy: LifecycleStrategy; events: LifecycleEvent[] } | null = null;
	let archivedDetailLoading = false;
	let sessionsLoaded = false;
	let loadError: string | null = null;
	let actionError: string | null = null;
	let actionNotice: string | null = null;
	let chosenId: string | null = null;
	let railFilter: RailFilter = 'all';
	let sideTab: SideTab = 'position';
	let blotTab: BlotTab = 'fills';
	let blotScope: BlotScope = 'all';
	let busy = false;
	let confirmSpec: (ConfirmSpec & { expiresAt: number; target: string; increasesExposure?: boolean }) | null = null;
	let confirmBusy = false;
	let clock = Date.now();
	let rowsNow = Date.now();
	let prices: Record<string, number> = {};
	let chartAtr: number | null = null;
	let chartRefresh = 0;
	let sessionRequest = 0;
	let sessionsAt = 0;
	let fleetSeq = 0;
	let statusAt = 0;
	let statusSeq = 0;
	let fleetFailed = false;
	let lastFleetAt = 0;
	let verifiedDashboard: ForvenDashboardResponse | null = null;
	let verifiedRisk: Awaited<ReturnType<typeof getForvenRisk>> | null = null;
	let confirmNetwork: string | null = null;
	let confirmScope = '';
	let confirmBudget = '';
	let fleetAttempted = false;
	let initialPicked = false;
	let stopTimers: Array<() => void> = [];
	let clockTimer: ReturnType<typeof setInterval> | null = null;
	let eventTimer: ReturnType<typeof setTimeout> | null = null;
	let unsubscribePrices: (() => void) | null = null;

	$: fresh = statusAt > 0 && clock - statusAt < 45_000;
	$: dash = mode === 'paper' ? $forvenDashboard : fresh ? verifiedDashboard : null;
	$: risk = mode === 'paper' ? $forvenRisk : fresh ? verifiedRisk : null;
	$: network = liveNetwork(dash);
	$: networkLabel = exchangeLabel(network);
	$: sessionStale = sessionsLoaded && clock - sessionsAt >= 45_000;
	$: unavailable = !!loadError || sessionStale || !sessionsLoaded ||
		(mode === 'live' && (!network || !risk || !dash));
	$: statsMap = statsByStrategy(fills);
	$: rows = sortRows(buildRows({ mode, sessions, fleet, stats: statsMap, prices, sliceUsd, now: rowsNow }));
	// A link is an identity constraint on every refresh, including same-route navigation.
	// Never resolve duplicates by the changing scorecard order or by a display name.
	$: requested = linkTarget($page.url);
	$: requestedStrategy = $page.url.searchParams.get('deskStrategy');
	$: if (requested !== null) archivedDetail = null;
	$: matches = !requested ? [] : rows.filter(({ session, sid }) =>
		requestedStrategy !== null
			? session.id === requested && (session.strategy_id ?? '') === requestedStrategy
			: session.id === requested || (sid === requested && (session.strategy_id || session.id.startsWith('compat:strategy:')))
	);
	$: selected = requested === null
		? rows.find((row) => row.session.id === chosenId) ?? null
		: matches.length === 1 ? matches[0] : null;
	$: selectedId = selected?.session.id ?? null;
	$: selectedSid = selected?.sid ?? null;
	$: expectations = Object.fromEntries(rows.map((row) => [row.sid, row.expectation]));
	$: sessionBlocks = Object.fromEntries(
		rows.filter((row) => row.session.status === 'blocked' && row.session.blocked_reason).map((row) => [row.sid, String(row.session.blocked_reason)])
	);
	$: rechecks = Object.fromEntries(rows.flatMap(({ sid, session }) =>
		mode === 'paper' && session.paper_revalidation ? [[sid, session.paper_revalidation] as const] : []
	));
	$: attention = buildAttention({ mode, dashboard: dash, risk, fleet, journal, expectations, sessionBlocks, rechecks, now: rowsNow });
	$: selectedRefusals = selectedSid ? journal.filter((event) => event.strategy_id === selectedSid && (event.kind === 'entry_refused' || event.kind === 'exit_refused')) : [];
	$: allLegs = rows.flatMap((row) => row.legs.map((leg, index) => ({ leg, math: row.legMath[index] })));
	$: openPnl = rows.some(row => row.openPnl === null) ? null : rows.reduce((sum, row) => sum + (row.openPnl ?? 0), 0);
	$: confirmedLegs = allLegs.filter(entry => !entry.leg.entryUnconfirmed);
	$: openLong = confirmedLegs.filter(entry => entry.leg.side === 'long').length;
	$: openShort = confirmedLegs.filter(entry => entry.leg.side === 'short').length;
	$: riskAtStops = allLegs.some(entry => entry.math?.risk == null) ? null
		: allLegs.reduce((sum, entry) => sum + (entry.math?.risk ?? 0), 0);
	$: selectedWarning = selected ? reconciliationWarning(selected.session) : null;
	$: maxBookRiskPct = rows.reduce<number | null>((max, row) => {
		const capital = num(row.session.capital);
		if (!capital || !row.legs.length) return max;
		if (row.legMath.some(math => math?.risk == null)) return max;
		const pct = (row.legMath.reduce((sum, math) => sum + (math?.risk ?? 0), 0) / capital) * 100;
		return max === null || pct > max ? pct : max;
	}, null);
	$: selectedMarket = selected ? market?.assets?.[selected.asset] ?? null : null;
	$: selectedLivePrice = selected ? livePrice(prices, selected.session.symbol) : null;
	$: budget = risk?.portfolio_budget_live ?? null;
	$: sliceUsd = num(budget?.capital_slice?.slice_usd);
	$: profile = (selected?.session.decision_params ?? selected?.session.params ?? {}).execution_profile as Record<string, unknown> | undefined;
	$: ticketEquity = mode === 'live' ? exchangeEquity(dash, clock) : num(selected?.session.capital);
	$: ticketLimits = mode === 'live' ? orderLimits(risk) : undefined;
	$: policy = accountPolicy(dash, risk);
	$: mainWallet = dash?.account?.source === 'exchange';
	$: walletFree = {
		long: walletMargin(dash, risk, 'long'),
		short: walletMargin(dash, risk, 'short'),
	};
	$: sessionNetworkMismatch = mode === 'live' && !!selected?.session.account_network && selected.session.account_network !== network;
	$: reviewScope = deskReviewScope(mode, dash, selected?.session.account_scope);
	$: budgetKey = JSON.stringify([ticketEquity, ticketLimits, mainWallet, walletFree, selected?.session.live_notional_ceiling_usd]);
	$: gatesBlocking = mode === 'live' ? [
		...blockingGates(dash).map((gate) => gate.name),
		...(selectedWarning ? ['Position verification pending'] : []),
		...(budget?.ceiling_error || selected?.session.ceiling_error ? ['Position caps unavailable'] : []),
		...(!reviewScope ? ['Wallet identity unavailable'] : []),
		...(unavailable || policy !== true ? ['Account status unavailable or blocked'] : []),
		...(!ticketLimits ? ['Risk limits unavailable'] : []),
		...(!ticketEquity ? ['Current exchange balance unavailable'] : []),
		...(sessionNetworkMismatch ? ['Session network mismatch'] : []),
	] : [];
	$: setPageContext({
		summary: selected
			? `${mode === 'live' ? 'Live Trading' : 'Paper Trading'}: ${selected.sid} on ${selected.session.symbol} (${selected.state.replace(/_/g, ' ')})`
			: archivedDetail
				? `Paper Trading: archived ${archivedDetail.strategy.display_id || archivedDetail.strategy.id}`
				: mode === 'live' ? 'Live Trading' : 'Paper Trading',
	});

	// ---- loading ----

	async function loadSessions(): Promise<void> {
		if (busy) return; // a returning action carries the truth; don't let a poll clobber it
		const request = ++sessionRequest;
		const requestedAt = Date.now();
		try {
			const next = await getPaperSessions(mode === 'live' ? { includeDeployed: true, onlyDeployed: true } : {});
			if (request !== sessionRequest || busy) return;
			if (!Array.isArray(next) || next.some(row => !row || typeof row.id !== 'string' || !row.id)) {
				throw new Error('Invalid session list. Refresh to try again.');
			}
			clock = Date.now();
			sessionsAt = requestedAt;
			sessions = next;
			loadError = null;
			rowsNow = Date.now();
			if (!sessionsLoaded) {
				sessionsLoaded = true;
				void loadMarket();
			}
		} catch (error) {
			if (request === sessionRequest) loadError = error instanceof Error ? error.message : 'Could not load the strategies.';
		}
	}

	async function loadStatus(): Promise<void> {
		const seq = ++statusSeq;
		const requestedAt = Date.now();
		const [d, r] = await Promise.allSettled([getForvenDashboard(), getForvenRisk()]);
		if (seq !== statusSeq) return;
		clock = Date.now();
		verifiedDashboard = d.status === 'fulfilled' ? d.value : null;
		verifiedRisk = r.status === 'fulfilled' ? r.value : null;
		statusAt = requestedAt;
		forvenDashboard.set(clock - requestedAt < 45_000 ? verifiedDashboard : null);
		forvenRisk.set(clock - requestedAt < 45_000 ? verifiedRisk : null);
	}

	async function loadFleet(): Promise<void> {
		const seq = ++fleetSeq;
		try {
			const next = await getFleet(mode);
			if (seq !== fleetSeq) return;
			if (!next || !Array.isArray(next.strategies)) throw new Error('Strategy scores unavailable');
			fleet = next;
			fleetFailed = false;
			lastFleetAt = Date.now();
		} catch {
			if (seq === fleetSeq) fleetFailed = true;
		} finally {
			if (seq === fleetSeq) fleetAttempted = true;
		}
	}

	async function loadJournal(): Promise<void> {
		try {
			const result = await getJournal(mode, { days: journalDays, limit: 600 });
			journal = result.events;
		} catch {
			/* keep the previous journal */
		}
	}

	async function loadFills(): Promise<void> {
		try {
			fills = (await getDeskFills(mode, 1000)).fills;
		} catch {
			/* keep the previous fills */
		}
	}

	async function loadMarket(): Promise<void> {
		const assets = [...new Set(sessions.map((session) => String(session.symbol ?? '').toUpperCase().split(/[/:_-]/)[0]).filter(Boolean))];
		if (!assets.length) return;
		try {
			market = await getMarketContext(assets, 72);
		} catch {
			/* funding and OI are optional context */
		}
	}

	async function loadSlow(): Promise<void> {
		const tasks: Array<Promise<unknown>> = [loadJournal(), loadFills(), loadMarket()];
		tasks.push(getSchedulerJobs().then((result) => { jobs = result; }).catch(() => undefined));
		if (mode === 'live' && blotTab === 'performance') tasks.push(loadEquity());
		if (mode === 'live') tasks.push(getProbationOverview().then((result) => { probation = result; }).catch(() => undefined));
		await Promise.allSettled(tasks);
	}

	async function loadEquity(): Promise<void> {
		try {
			equity = await getForvenEquityHistory();
		} catch {
			/* optional */
		}
	}

	async function loadArchived(): Promise<void> {
		if (archivedLoaded || archivedLoading) return;
		archivedLoading = true;
		try {
			const list = await listLifecycleStrategies({ state: 'archived', limit: 200, offset: 0 });
			archived = [...list].sort((a, b) => (parseTs(b.updated_at ?? b.created_at) ?? 0) - (parseTs(a.updated_at ?? a.created_at) ?? 0));
			archivedLoaded = true;
		} catch (error) {
			actionError = error instanceof Error ? error.message : 'Could not load archived strategies.';
		} finally {
			archivedLoading = false;
		}
	}

	async function openArchived(strategy: LifecycleStrategy): Promise<void> {
		leaveLink();
		archivedDetail = { strategy, events: [] };
		archivedDetailLoading = true;
		try {
			const detail = await getLifecycleStrategy(strategy.id);
			if (archivedDetail?.strategy.id === strategy.id) archivedDetail = { strategy: detail.strategy, events: detail.events };
		} catch (error) {
			actionError = error instanceof Error ? error.message : 'Could not load that strategy.';
		} finally {
			archivedDetailLoading = false;
		}
	}

	$: if (railFilter === 'archived' && mode === 'paper') void loadArchived();
	// Only an ordinary entry can fall back to the first row. Wait for the
	// scorecard so a blocked strategy retains its usual priority.
	$: if (!initialPicked && sessionsLoaded && fleetAttempted && rows.length) {
		initialPicked = true;
		chosenId = defaultSession(rows.map((row) => row.session.id));
		if (rows.some((row) => row.legs.length)) blotTab = 'positions';
	}
	$: if (blotTab === 'performance' && mode === 'live' && !equity) void loadEquity();

	function linkTarget(url: URL): string | null {
		const targets = url.searchParams.getAll('select');
		const strategies = url.searchParams.getAll('deskStrategy');
		if (!targets.length && !strategies.length) return null;
		if (strategies.length > 1) return '';
		return targets.length === 1 ? targets[0].trim() : '';
	}

	function leaveLink(): void {
		if (requested === null) return;
		const url = new URL($page.url);
		url.searchParams.delete('select');
		url.searchParams.delete('deskStrategy');
		requested = null;
		void goto(url, { replaceState: true, noScroll: true, keepFocus: true, state: $page.state });
	}

	function defaultSession(ids: string[]): string {
		try {
			const stored = window.localStorage.getItem(STORAGE_KEY);
			if (stored && ids.includes(stored)) return stored;
		} catch {
			// Storage can be blocked.
		}
		return ids[0];
	}

	function writeStored(id: string | null): void {
		try {
			if (id) window.localStorage.setItem(STORAGE_KEY, id);
			else window.localStorage.removeItem(STORAGE_KEY);
		} catch {
			/* storage can be blocked */
		}
	}

	function selectSession(id: string, tab?: SideTab): void {
		const candidates = sessions.filter((session) => session.id === id);
		if (candidates.length !== 1 || !id.trim()) return;
		// A deliberate choice must survive history navigation and reload even
		// if the session later disappears or its id is reused by another strategy.
		const url = new URL($page.url);
		url.searchParams.set('select', id);
		url.searchParams.set('deskStrategy', candidates[0].strategy_id ?? '');
		if (url.href !== $page.url.href) {
			if (!confirmBusy && selectedId !== id) confirmSpec = null;
			void goto(url, { noScroll: true, keepFocus: true, state: $page.state });
		}
		archivedDetail = null;
		if (railFilter === 'archived') railFilter = 'all';
		if (tab) sideTab = tab;
		writeStored(id);
	}

	let attentionTarget: string | null = null;
	let strategyPanel: HTMLElement;
	$: if (attentionTarget && selectedId === attentionTarget && strategyPanel) {
		attentionTarget = null;
		void focusPanel(strategyPanel);
	}

	async function focusPanel(panel: HTMLElement): Promise<void> {
		await tick();
		panel.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll: true });
		panel.scrollIntoView?.({ block: 'start' });
	}

	function showAttention(strategyId: string, tab?: SideTab): void {
		const candidates = rows.filter(row => row.sid === strategyId);
		if (candidates.length !== 1) {
			actionError = 'This strategy has no unique active session. Refresh and select the session from the list.';
			return;
		}
		attentionTarget = candidates[0].session.id;
		selectSession(attentionTarget, tab);
	}

	async function handleSelectEvent(event: Event): Promise<void> {
		const sessionId = String((event as CustomEvent<{ sessionId?: string }>).detail?.sessionId ?? '').trim();
		if (!sessionId) return;
		if (!sessions.some((session) => session.id === sessionId)) await loadSessions();
		if (sessions.some((session) => session.id === sessionId)) selectSession(sessionId);
	}

	function handleTradeEvent(): void {
		if (eventTimer) return;
		eventTimer = setTimeout(() => {
			eventTimer = null;
			void Promise.allSettled([loadSessions(), loadFills(), loadJournal(), loadFleet()]);
			chartRefresh += 1;
		}, 900);
	}

	// ---- actions ----

	function updateSession(next: PaperTradingSession): void {
		sessions = sessions.map((session) => (session.id === next.id ? next : session));
		rowsNow = Date.now();
	}

	async function runAction(label: DeskAction, fn: () => Promise<PaperTradingSession>, notice: string): Promise<void> {
		if (busy || !selected) return;
		const before = selected.session;
		++sessionRequest;
		busy = true;
		actionError = null;
		actionNotice = null;
		try {
			const result = await fn();
			const warning = actionWarning(label, before, result);
			if (result?.id === before.id && result.symbol === before.symbol && result.account_scope === before.account_scope) {
				updateSession(result);
			}
			if (warning) actionError = warning;
			else actionNotice = notice;
		} catch (error) {
			actionError = error instanceof ApiOutcomeUnknownError
				? `${label} outcome unknown. Refresh positions and verify the result before retrying.`
				: `${label} failed. ${error instanceof Error ? error.message : 'Refresh the desk and check the position.'}`;
		} finally {
			busy = false;
		}
		chartRefresh += 1;
		void Promise.allSettled([loadSessions(), loadFills(), loadJournal(), loadFleet(), mode === 'live' ? loadStatus() : Promise.resolve()]);
	}

	// Never let a pending confirmation outlive the session or position it described.
	// Price ticks change the estimate, but do not change the position's identity.
	function actionTarget(row: DeskRow | null): string {
		if (!row) return '';
		const leg = row.legs[0];
		return JSON.stringify([row.session.id, row.sid, row.session.symbol, leg?.id, leg?.symbol,
			leg?.side, leg?.openedMs, leg?.entry, leg?.size, leg?.book, leg?.positionReview,
			leg?.pendingOpen, leg?.pendingClose, leg?.entryUnconfirmed, row.session.pending_close_reconcile]);
	}

	// A successful background refresh must not extend an operator's review.
	function expireReview(): void {
		confirmSpec = null;
		actionError = 'Action review expired. Review the action again before confirming.';
	}

	$: if (confirmSpec && !confirmBusy && clock >= confirmSpec.expiresAt) expireReview();

	$: if (confirmSpec && !confirmBusy && (archivedDetail || actionTarget(selected) !== confirmSpec.target
		|| unavailable || sessionNetworkMismatch || confirmScope !== reviewScope || (mode === 'live' && confirmNetwork !== network) || (mode === 'live' && confirmSpec.increasesExposure && (gatesBlocking.length || confirmBudget !== budgetKey)))) {
		confirmSpec = null;
		actionError = 'The strategy, position or account status changed. Review it again before confirming.';
	}

	function openConfirm(row: DeskRow, spec: ConfirmSpec & { increasesExposure?: boolean }): void {
		if (unavailable || !reviewScope || row.session.id !== selected?.session.id || (mode === 'live' && row.session.account_network && row.session.account_network !== network)
			|| (spec.increasesExposure && gatesBlocking.length)) {
			actionError = 'Refresh account status before reviewing this action.';
			return;
		}
		confirmNetwork = network;
		confirmScope = reviewScope;
		confirmBudget = budgetKey;
		actionError = null;
		confirmSpec = { ...spec, target: actionTarget(row), expiresAt: Date.now() + 45_000 };
	}

	async function confirmNow(): Promise<void> {
		if (!confirmSpec || confirmBusy || archivedDetail || actionTarget(selected) !== confirmSpec.target) return;
		if (Date.now() >= confirmSpec.expiresAt) return expireReview();
		if (unavailable || confirmScope !== reviewScope || (mode === 'live' && (network !== confirmNetwork || Date.now() - statusAt >= 45_000))
			|| Date.now() - sessionsAt >= 45_000
			|| (mode === 'live' && selected?.session.account_network && selected.session.account_network !== network)
			|| (mode === 'live' && confirmSpec.increasesExposure && (!exchangeEquity(dash, Date.now()) || gatesBlocking.length || confirmBudget !== budgetKey))) {
			confirmSpec = null;
			actionError = 'Account status changed. Review the action again.';
			return;
		}
		confirmBusy = true;
		try {
			await confirmSpec.run();
		} finally {
			confirmBusy = false;
			confirmSpec = null;
		}
	}

	const liveWarn = (text: string) => (mode === 'live' ? `Hyperliquid ${networkLabel}. ${text}` : `Paper: ${text}`);

	function positionAction(sessionId: string, action: PositionAction): void {
		const row = rows.find((candidate) => candidate.session.id === sessionId);
		const leg = row?.legs[0];
		const math = row?.legMath[0];
		if (!row || !leg?.primary) return;
		if (leg.pendingClose || row.session.pending_close_reconcile || (action.kind !== 'close' &&
			(leg.pendingOpen || leg.entryUnconfirmed || !math))) {
			actionError = reconciliationWarning(row.session) || 'Refresh the position and verify its current mark first.';
			return;
		}
		const review = leg.positionReview;
		if (!review || !/^[0-9a-f]{64}$/.test(review)) {
			actionError = 'Position details are incomplete. Refresh the desk before trying again.';
			return;
		}
		const asset = legAsset(leg, row.asset);
		const label = `${cap1(leg.side)} ${fmtQty(leg.size)} ${asset}`;
		const est = (fraction: number) => math ? `${fmtUsd(math.pnl * fraction, { signed: true })} at ${fmtPx(math.mark)}`
			: 'Unavailable. Check the venue before confirming.';
		const fill = mode === 'live' ? 'Market, reduce-only' : 'Paper fill at the mid';
		switch (action.kind) {
			case 'close':
				openConfirm(row, {
					title: `Close ${leg.side} ${asset}`,
					warn: liveWarn(mode === 'live'
						? (leg.entryUnconfirmed ? 'Entry unconfirmed. Check the actual fill at the venue first. This requests a reduce-only exit for up to the requested quantity.' : 'This sends a reduce-only market order.')
						: 'The simulated position closes at the current mid.'),
					rows: [['Strategy', row.sid], ['Order', `${fill}, ${fmtQty(leg.size)} ${asset}`], ['Estimated P&L', est(1)]],
					cta: 'Close position',
					danger: true,
					run: () => runAction('Close', () => closePaperPosition(sessionId, undefined, confirmScope, review), `Closed ${label}.`),
				});
				break;
			case 'partial': {
				const pct = action.pct ?? 50;
				openConfirm(row, {
					title: `Close ${pct}% of ${leg.side} ${asset}`,
					warn: liveWarn(mode === 'live' ? 'This sends a reduce-only market order.' : 'part of the simulated position closes at the mid.'),
					rows: [['Order', `${fill}, ${fmtQty((leg.size * pct) / 100)} ${asset}`], ['Estimated P&L', est(pct / 100)], ['Left open', `${fmtQty(leg.size * (1 - pct / 100))} ${asset}`]],
					cta: `Close ${pct}%`,
					danger: true,
					run: () => runAction('Partial close', () => partialClosePaperPosition(sessionId, { pct }, confirmScope, review), `Closed ${pct}% of ${label}.`),
				});
				break;
			}
			case 'breakeven':
				openConfirm(row, {
					title: 'Move the stop to entry',
					warn: liveWarn(mode === 'live' ? 'This replaces the resting stop order on Hyperliquid.' : 'the simulated stop moves.'),
					rows: [['Stop', `${fmtPx(leg.stop)} → ${fmtPx(leg.entry)}`], ['Loss if it fills', `${math?.risk != null ? fmtUsd(-math.risk) : 'no stop'} → about $0 before fees`]],
					cta: 'Move stop',
					run: () => runAction('Stop move', () => adjustPaperStopLoss(sessionId, leg.entry, confirmScope, review), `Stop moved to entry on ${row.sid}.`),
				});
				break;
			case 'flip': {
				const opposite = leg.side === 'long' ? 'short' : 'long';
				if (mode === 'live' && !walletFree[opposite]) {
					actionError = 'Verify available wallet margin before reversing a position.';
					return;
				}
				openConfirm(row, {
					increasesExposure: true,
					title: `Flip ${asset} to ${opposite}`,
					warn: liveWarn(mode === 'live' ? 'This closes the position and opens the opposite side.' : 'the simulated position closes and the opposite side opens at the mid.'),
					rows: [['Step 1', `Close ${label} (${est(1)})`], ['Step 2', `Open ${opposite} ${fmtQty(leg.size)} ${asset}`], ['Stop', 'The new side needs its own stop']],
					cta: `Flip to ${opposite}`,
					danger: true,
					run: () => runAction('Flip', () => flipPaperPosition(sessionId, confirmScope, review), `Flipped ${row.sid} to ${opposite}.`),
				});
				break;
			}
			case 'pause':
			case 'resume': {
				const paused = action.kind === 'pause';
				openConfirm(row, {
					title: paused ? 'Pause auto-management' : 'Resume auto-management',
					warn: 'No order is placed.',
					rows: [['Effect', paused ? 'The strategy stops managing this position; you own the exit' : 'The strategy manages the exit again'], ['Stop', 'Stays where it is']],
					cta: paused ? 'Pause' : 'Resume',
					run: () => runAction('Auto-management', () => setPaperAutoManagement(sessionId, paused, confirmScope, review), paused ? `${row.sid} is yours to manage.` : `${row.sid} is back under the strategy.`),
				});
				break;
			}
			case 'setStop':
			case 'clearStop': {
				const price = action.kind === 'setStop' ? action.price ?? null : null;
				openConfirm(row, {
					title: price !== null ? 'Move the stop' : 'Remove the stop',
					warn: liveWarn(mode === 'live' ? 'This replaces the resting stop order on Hyperliquid.' : 'the simulated stop changes.'),
					rows: [['Stop', `${fmtPx(leg.stop)} → ${price !== null ? fmtPx(price) : 'none'}`], ['Loss if it fills', price !== null ? fmtUsd(-Math.abs(leg.entry - price) * leg.size) : 'unbounded']],
					cta: price !== null ? 'Move stop' : 'Remove stop',
					danger: price === null,
					run: () => runAction('Stop change', () => adjustPaperStopLoss(sessionId, price, confirmScope, review), price !== null ? `Stop set to ${fmtPx(price)} on ${row.sid}.` : `Stop removed on ${row.sid}.`),
				});
				break;
			}
			case 'setTarget':
			case 'clearTarget': {
				const price = action.kind === 'setTarget' ? action.price ?? null : null;
				openConfirm(row, {
					title: price !== null ? 'Set a target' : 'Remove the target',
					warn: liveWarn(mode === 'live' ? 'This rests a reduce-only take-profit on Hyperliquid.' : 'the simulated target changes.'),
					rows: [['Target', `${leg.takeProfit !== null ? fmtPx(leg.takeProfit) : 'none'} → ${price !== null ? fmtPx(price) : 'none'}`]],
					cta: price !== null ? 'Set target' : 'Remove target',
					run: () => runAction('Target change', () => adjustPaperTakeProfit(sessionId, price, confirmScope, review), price !== null ? `Target set to ${fmtPx(price)} on ${row.sid}.` : `Target removed on ${row.sid}.`),
				});
				break;
			}
		}
	}

	function reviewOrder(review: TicketReview): void {
		if (!selected) return;
		const row = selected;
		const result = review.result;
		const options = review.options;
		openConfirm(row, {
			increasesExposure: true,
			title: `Open ${review.direction} ${row.asset}`,
			warn: liveWarn(mode === 'live'
				? `This places a market order, then rests a reduce-only stop at ${fmtPx(review.stop)}.`
				: 'a simulated position opens at the current mid; no real order is sent.'),
			rows: [
				['Strategy', `${row.sid} · ${row.name}`],
				['Size', options.riskPct !== undefined ? `${fmtPct(options.riskPct, 2, false)} risk, about ${fmtQty(result.size)} ${row.asset}` : `${fmtQty(options.size)} ${row.asset}`],
				['Order value', `about ${fmtUsd(result.notional)}`],
				['Leverage · margin', `${result.leverage}× · ${fmtUsd(result.margin)}`],
				['Stop · loss if it fills', review.stop !== null ? `${fmtPx(review.stop)} · ${fmtUsd(result.riskUsd !== null ? -result.riskUsd : null)}` : 'none'],
				['Target', review.takeProfit !== null ? `${fmtPx(review.takeProfit)}${result.rr !== null ? ` · ${result.rr.toFixed(2)}R` : ''}` : 'strategy exit'],
				...(mode === 'live' ? [['Wallet', mainWallet ? 'Main wallet' : `${cap1(review.direction)} wallet`] as [string, string]] : []),
			],
			cta: mode === 'live' ? `Place ${network} ${review.direction}` : `Open paper ${review.direction}`,
			danger: mode === 'live',
			run: () => runAction('Open', () => openManualPaperPosition(row.session.id, options, confirmScope), `Opened ${review.direction} ${row.asset} on ${row.sid}.`),
		});
	}

	function saveCeiling(value: number): void {
		if (!selected) return;
		const row = selected;
		openConfirm(row, {
			increasesExposure: true,
			title: `Set ${row.sid}'s go-live ceiling`,
			warn: `The position cap is ${fmtUsd(value)} per asset. System sizing and the account risk limits still apply.`,
			rows: [['Current', num(row.session.live_notional_ceiling_usd) !== null ? fmtUsd(row.session.live_notional_ceiling_usd) : 'not set'], ['New', fmtUsd(value)]],
			cta: 'Save ceiling',
			run: () => runAction('Ceiling', async () => {
				const saved = await setLiveNotionalCeiling(row.sid, value, confirmScope);
				if (!saved.ok || saved.strategy_id !== row.sid || saved.ceiling?.ceiling_usd !== value) {
					throw new Error('Cap change unconfirmed. Refresh Risk before retrying.');
				}
				return { ...row.session, live_notional_ceiling_usd: value };
			}, `Ceiling for ${row.sid} set to ${fmtUsd(value)}.`),
		});
	}

	// ---- keyboard ----

	function onKey(event: KeyboardEvent): void {
		if (confirmSpec) return;
		const target = event.target as HTMLElement | null;
		const tag = (target?.tagName ?? '').toLowerCase();
		if (tag === 'input' || tag === 'textarea' || tag === 'select' || target?.isContentEditable || event.metaKey || event.ctrlKey || event.altKey) return;
		const visible = rows;
		const index = visible.findIndex((row) => row.session.id === selectedId);
		if (event.key === 'ArrowDown' || event.key === 'j') {
			const next = visible[Math.min(visible.length - 1, index + 1)];
			if (next) { event.preventDefault(); selectSession(next.session.id); }
		} else if (event.key === 'ArrowUp' || event.key === 'k') {
			const next = visible[Math.max(0, index - 1)];
			if (next) { event.preventDefault(); selectSession(next.session.id); }
		} else if (['1', '2', '3', '4'].includes(event.key)) {
			sideTab = SIDE_TABS[Number(event.key) - 1][0];
		} else if (event.key === ']' || event.key === '[') {
			const at = BLOT_TABS.indexOf(blotTab);
			blotTab = BLOT_TABS[(at + (event.key === ']' ? 1 : BLOT_TABS.length - 1)) % BLOT_TABS.length];
		} else if (event.key === 'a') {
			blotScope = blotScope === 'all' ? 'strategy' : 'all';
		}
	}

	// ---- lifecycle ----

	onMount(() => {
		unsubscribePrices = forvenLivePrices.subscribe((map) => {
			prices = map ?? {};
		});
		window.addEventListener('forven:event', handleTradeEvent);
		window.addEventListener('forven:reconnected', onVisible);
		window.addEventListener('forven:select-session', handleSelectEvent);
		clockTimer = setInterval(() => (clock = Date.now()), 1000);
		// First load runs even in a background tab; the refresh cadence then pauses
		// while the tab is hidden and catches up when it is shown again.
		void Promise.allSettled([loadFast(), loadFleet(), loadSlow()]);
		stopTimers = [every(15_000, loadFast), every(30_000, loadFleet), every(60_000, loadSlow)];
		document.addEventListener('visibilitychange', onVisible);
	});

	async function loadFast(): Promise<void> {
		await Promise.allSettled([loadSessions(), loadStatus()]);
	}

	function every(ms: number, fn: () => Promise<void>): () => void {
		let inFlight = false;
		const id = setInterval(async () => {
			if (document.hidden || inFlight) return;
			inFlight = true;
			try {
				await fn();
			} finally {
				inFlight = false;
			}
		}, ms);
		return () => clearInterval(id);
	}

	function onVisible(): void {
		if (document.hidden) return;
		clock = Date.now();
		void Promise.allSettled([loadFast(), loadFleet()]);
	}

	onDestroy(() => {
		statusSeq++;
		sessionRequest++;
		fleetSeq++;
		stopTimers.forEach((stop) => stop());
		unsubscribePrices?.();
		if (clockTimer) clearInterval(clockTimer);
		if (eventTimer) clearTimeout(eventTimer);
		if (typeof window !== 'undefined') {
			window.removeEventListener('forven:event', handleTradeEvent);
			window.removeEventListener('forven:reconnected', onVisible);
			window.removeEventListener('forven:select-session', handleSelectEvent);
			document.removeEventListener('visibilitychange', onVisible);
		}
	});

	const tabClass = (on: boolean) => `whitespace-nowrap border-b-2 px-2.5 pb-2.5 pt-2 text-[13px] ${on ? 'border-sc-ink text-sc-ink' : 'border-transparent text-sc-ink3 hover:text-sc-ink2'}`;
</script>

<svelte:window on:keydown={onKey} />

<div class="flex h-full min-h-0 flex-col overflow-hidden bg-sc-bg" data-testid={`trading-desk-${mode}`}>
	<div class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden px-4 py-3">
		<div class="mx-auto grid max-w-[1680px] gap-2.5">
			<header class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
				<div class="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
					<h1 class="text-[22px] font-semibold text-sc-ink">{mode === 'live' ? 'Live trades' : 'Paper trades'}</h1>
					<span class="text-[12.5px] text-sc-ink3">{mode === 'live' ? networkLabel : 'Simulated trades at live market prices. No real orders are sent.'}</span>
				</div>
				<div class="flex items-center gap-4 text-sc-accent">
					<a href={`/risk?scope=${mode}`} class="hover:underline">Review {mode} risk</a>
					<a href="/all-trades" data-sveltekit-preload-data="hover" class="hover:underline">All trades →</a>
				</div>
			</header>

			{#if actionError && actionError !== selectedWarning}
				<div class="flex items-start justify-between gap-3 rounded-md border border-[#e5574f]/45 bg-[#e5574f]/10 px-3 py-2 text-[12.5px] text-[#f3b1ab]" role="alert">
					<span>{actionError}</span>
					<button type="button" class="text-[12px] underline underline-offset-2" on:click={() => (actionError = null)}>Dismiss</button>
				</div>
			{:else if actionNotice}
				<div class="flex items-start justify-between gap-3 rounded-md border border-[#3cc48f]/40 bg-[#3cc48f]/10 px-3 py-2 text-[12.5px] text-[#9fe3c4]" role="status">
					<span>{actionNotice}</span>
					<button type="button" class="text-[12px] underline underline-offset-2" on:click={() => (actionNotice = null)}>Dismiss</button>
				</div>
			{/if}

			{#if budget?.ceiling_error || selected?.session.ceiling_error}
				<p role="alert" class="rounded border border-red-800 bg-red-950/20 p-3 text-red-300">
					{budget?.ceiling_error || selected?.session.ceiling_error} <a class="underline" href="/risk?scope=live">Review Risk</a>
				</p>
			{/if}
			<DeskStatusLine {mode} dashboard={dash} {policy} accountBlocked={gatesBlocking.length > 0} {jobs} wsConnected={$forvenWsConnected} now={clock} />
			{#if mode === 'live'}
				<DeskSlots />
				{#if sessionNetworkMismatch && !unavailable}
					<div role="status" class="text-sm text-amber-300">The strategy and dashboard report different networks. <button class="underline" on:click={() => void loadFast()}>Refresh</button></div>
				{:else if selected && !reviewScope && !unavailable}
					<div role="status" class="text-sm text-amber-300">Waiting for the strategy and dashboard to confirm the same wallet. <button class="underline" on:click={() => void loadFast()}>Refresh</button></div>
				{:else if dash?.account?.degraded}
					<div role="status" class="text-sm text-amber-300">Wallet data is incomplete. New orders need a current balance.</div>
				{/if}
			{/if}
			{#if unavailable || fleetFailed}
				<div role="status" class="text-sm text-amber-300">{#if !statusAt && !loadError && !fleetFailed}Checking account and strategy data…{:else}Some account or strategy data is unavailable.{/if}
					{#if mode === 'live' && statusAt && !fresh}Account data last requested at {new Date(statusAt).toLocaleTimeString()}. {/if}
					{#if (sessionStale || loadError) && sessionsAt}Sessions last checked at {new Date(sessionsAt).toLocaleTimeString()}. {/if}
					{#if fleetFailed && lastFleetAt}Strategy scores last updated {new Date(lastFleetAt).toLocaleTimeString()}.{/if} <button class="underline" on:click={() => { void loadFast(); void loadFleet(); }}>Retry</button></div>
			{:else if sessionsLoaded}
			<DeskAccountStrip {mode} dashboard={dash} {risk} {fleet} {sessions} {openPnl} openLegs={confirmedLegs.length} pendingEntries={allLegs.length - confirmedLegs.length} {openLong} {openShort} {riskAtStops} {maxBookRiskPct} now={clock} />
			{#if rows.length || attention.length}
			<DeskAttention {mode} items={attention} on:show={(event) => showAttention(event.detail.strategyId, event.detail.tab)} />
			{/if}
			{/if}
			{#if mode === 'live'}<DeskProbation overview={probation} />{/if}

			<div class="grid gap-2.5 lg:grid-cols-[272px_minmax(0,1fr)] 2xl:grid-cols-[292px_minmax(0,1fr)_372px]">
				<DeskStrategyRail
					{mode}
					{rows}
					selectedId={archivedDetail ? null : selectedId}
					filter={railFilter}
					{archived}
					{archivedLoading}
					probation={probationById}
					selectedArchivedId={archivedDetail?.strategy.id ?? null}
					now={clock}
					on:select={(event) => selectSession(event.detail)}
					on:filter={(event) => (railFilter = event.detail)}
					on:selectArchived={(event) => void openArchived(event.detail)}
				/>

				{#if archivedDetail}
					<section class="grid min-h-[440px] place-items-center rounded-md border border-sc-line bg-sc-panel px-6 text-center text-[12.5px] text-sc-ink3">
						Archived strategies have no live chart. Their history is in the panel{archivedDetail ? ` for ${archivedDetail.strategy.display_id || archivedDetail.strategy.id}` : ''}.
					</section>
				{:else if selected}
					<DeskChart
						session={selected.session}
						name={selected.name}
						legs={selected.legs.filter(leg => !leg.entryUnconfirmed)}
						refusals={selectedRefusals}
						market={selectedMarket}
						asset={selected.asset}
						livePrice={selectedLivePrice}
						refreshToken={chartRefresh}
						now={clock}
						bind:atr={chartAtr}
					/>
				{:else}
					<section class="grid min-h-[440px] place-items-center rounded-md border border-sc-line bg-sc-panel px-6 text-center text-[12.5px] text-sc-ink3">
						{#if loadError}
							Could not load the strategies: {loadError}
						{:else if !sessionsLoaded}
							Loading {mode === 'live' ? 'live' : 'paper'} strategies…
						{:else if requested !== null}
							<div class="grid max-w-sm gap-2 break-words" role="status" data-testid="desk-target-unavailable">
								<strong class="text-sc-ink">{requested || 'This link'} · no unique active session</strong>
								<p>{matches.length > 1 ? 'Multiple sessions match. Choose one from the list.' : 'This strategy may have been archived or moved to another desk.'} No strategy is selected.</p>
								<a class="text-sc-ink underline" href="/all-trades">Return to All Trades</a>
							</div>
						{:else if chosenId && rows.length}
							The selected session is no longer available. Select a strategy from the list.
						{:else}
							{mode === 'live' ? 'No deployed strategies.' : 'No paper strategies yet.'}
							<a class="underline" href={mode === 'live' ? '/paper-trades' : '/lab'}>{mode === 'live' ? 'Review paper strategies' : 'Review strategies in The Forge'}</a>
						{/if}
					</section>
				{/if}

				<aside bind:this={strategyPanel} class="flex min-w-0 scroll-mt-16 flex-col overflow-hidden rounded-md border border-sc-line bg-sc-panel lg:col-span-2 2xl:col-span-1" aria-label="Strategy panel">
					{#if archivedDetail}
						<div class="border-b border-sc-line px-3 py-2 text-[13px] font-semibold text-sc-ink">Archived</div>
						<div class="grid content-start gap-3 overflow-y-auto p-3 2xl:max-h-[820px]">
							<DeskArchivedPanel strategy={archivedDetail.strategy} events={archivedDetail.events} loading={archivedDetailLoading} />
						</div>
					{:else}
						<div class="flex gap-0.5 overflow-x-auto border-b border-sc-line px-1.5" role="tablist" aria-label="Strategy panel">
							{#each SIDE_TABS as [key, text]}
								<button type="button" role="tab" class={tabClass(sideTab === key)} aria-selected={sideTab === key} on:click={() => (sideTab = key)}>{text}</button>
							{/each}
						</div>
						<div class="grid content-start gap-3 overflow-y-auto p-3 2xl:max-h-[820px]">
							{#if !selected}
								<p class="py-6 text-center text-[12.5px] text-sc-ink3">Select a strategy.</p>
							{:else if sideTab === 'position'}
								{#if selected.legs.length}
									{#each selected.legs as leg, index (leg.id || index)}
										<DeskPositionCard
											{mode}
											{leg}
											math={selected.legMath[index]}
											sessionWarning={leg.primary ? selectedWarning : null}
											exitPending={leg.primary && selected.session.pending_close_reconcile === true}
											asset={legAsset(leg, selected.asset)}
											timeframe={selected.timeframe}
											leverage={num(selected.session.leverage) ?? 1}
											market={market?.assets?.[legAsset(leg, selected.asset)] ?? null}
											busy={busy || unavailable || sessionNetworkMismatch}
											legIndex={index}
											legCount={selected.legs.length}
											on:action={(event) => selected && positionAction(selected.session.id, event.detail)}
										/>
									{/each}
								{:else if selectedWarning || selected.session.position || selected.session.positions?.length}
									<p role="alert" class="rounded-md border border-amber-700 p-3 text-amber-300">
										{selectedWarning || 'Incomplete position. Refresh the desk and verify exposure before trading.'}
									</p>
								{:else}
									<div class="grid gap-1 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2.5">
										<span class="font-semibold text-sc-ink">Flat · no {mode} position</span>
										<span class="text-[12px] text-sc-ink3">Watching for {selected.session.trade_mode === 'short_only' ? 'a short' : selected.session.trade_mode === 'long_only' ? 'a long' : 'a long or short'}. The strategy acts on {selected.timeframe} bar closes.</span>
									</div>
									<DeskOrderTicket
										{mode}
										strategyId={selected.sid}
										asset={selected.asset}
										tradeMode={selected.session.trade_mode}
										price={selectedLivePrice ?? (num(selected.session.current_price) || null)}
										equity={ticketEquity}
										takerBps={num(selected.session.taker_fee_bps) ?? 4.5}
										validatedLeverage={num(selected.session.leverage) ?? 1}
										riskPerTrade={num(profile?.risk_per_trade)}
										{sliceUsd}
										atr={chartAtr}
										atrMultiplier={num(profile?.atr_stop_multiplier) ?? 2}
										ceilingUsd={num(selected.session.live_notional_ceiling_usd)}
										{walletFree} {mainWallet}
										limits={ticketLimits}
										{gatesBlocking}
										{network}
										busy={busy || unavailable || sessionNetworkMismatch}
										on:review={(event) => reviewOrder(event.detail)}
									/>
								{/if}
							{:else if sideTab === 'why'}
								<DeskWhyPanel {mode} row={selected} dashboard={dash} {risk} {fleet} refusals={selectedRefusals} now={rowsNow} />
							{:else if sideTab === 'expect'}
								<DeskStrategyPerformance {mode} row={selected} />
								<div class="mt-4 grid gap-2 border-t border-sc-line pt-3">
									<h4 class="text-[12.5px] font-semibold text-sc-ink">Against the backtest</h4>
									<DeskExpectationPanel {mode} row={selected} />
								</div>
							{:else}
								<DeskDetailsPanel {mode} row={selected} {sliceUsd} busy={busy || unavailable || sessionNetworkMismatch} on:saveCeiling={(event) => saveCeiling(event.detail)} />
							{/if}
						</div>
					{/if}
				</aside>
			</div>

			<DeskBlotter
				{mode}
				{network}
				{rows}
				{fills}
				{journal}
				{journalDays}
				{fleet}
				{risk}
				{equity}
				{selectedSid}
				selectedSessionId={selectedId}
				tab={blotTab}
				scope={blotScope}
				busy={busy || unavailable}
				now={rowsNow}
				on:tab={(event) => (blotTab = event.detail)}
				on:scope={(event) => (blotScope = event.detail)}
				on:select={(event) => selectSession(event.detail)}
				on:close={(event) => { selectSession(event.detail, 'position'); positionAction(event.detail, { kind: 'close' }); }}
			/>

			<p class="pb-2 text-[11.5px] text-sc-ink3">Keys: ↑ ↓ strategies · 1–4 panel tabs · [ ] blotter tabs · A blotter scope.</p>
		</div>
	</div>
</div>

{#if confirmSpec}
	<DeskConfirmDialog spec={confirmSpec} busy={confirmBusy} live={mode === 'live'} on:cancel={() => { if (!confirmBusy) confirmSpec = null; }} on:confirm={confirmNow} />
{/if}
