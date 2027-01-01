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
	import { ApiError, ApiOutcomeUnknownError } from '$lib/api/core';
	import { actionWarning, reconciliationWarning, sameDeskSession, type DeskAction, type PositionChange } from '$lib/utils/tradingDesk/reconciliation';
	import { getSchedulerJobs, type LiveFleet, type SchedulerJobSummary } from '$lib/api/dashboard';
	import { getDeskFills, getFleet, getMarketContext, type DeskFill, type DeskMode, type MarketContext } from '$lib/api/desk';
	import { forvenDashboard, forvenRisk } from '$lib/stores/forven';
	import { forvenLivePrices, forvenWsConnected } from '$lib/stores/forvenWebSocket';
	import { getProbationOverview, type ProbationOverview } from '$lib/api/probation';
	import { setPageContext } from '$lib/stores/pageContext';
	import { buildAttention, type AttentionItem, type SideTab } from '$lib/utils/tradingDesk/attention';
	import { fmtTime, cap1, fmtPct, fmtPx, fmtQty, fmtUsd, num, parseTs } from '$lib/utils/tradingDesk/format';
	import { dashboardMarks, exchangeLabel, liveNetwork } from '$lib/utils/liveDashboard';
	import { accountPolicy, blockingGates, deskReviewScope, exchangeEquity, orderLimits, walletMargin } from '$lib/utils/tradingDesk/gates';
	import { legAsset, stopPnlUsd } from '$lib/utils/tradingDesk/position';
	import { buildRows, livePrice, sortRows, statsByStrategy, type DeskRow, type RailFilter } from '$lib/utils/tradingDesk/rows';
	import { emptyJournal, journalNotice, readJournal, JOURNAL_DAYS } from '$lib/utils/tradingDesk/journal';
	import type { FillHistory } from '$lib/utils/tradingDesk/stats';
	import DeskEvidence from './DeskEvidence.svelte';
	import DeskPortfolioHistory from './DeskPortfolioHistory.svelte';
	import DeskPortfolioRisk from './DeskPortfolioRisk.svelte';
	import { exposureOf, realizedCurve } from '$lib/utils/tradingDesk/portfolio';
	import DeskIcon from './DeskIcon.svelte';
	import { reviewHalt } from '$lib/stores/operatorReview';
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
	import PortfolioBudgetStrip from '$lib/components/portfolio/PortfolioBudgetStrip.svelte';
	import DeskSlots from './DeskSlots.svelte';

	import type { Venue } from '$lib/api/exchangeAccount';
	import ExchangeAccount from '$lib/components/portfolio/ExchangeAccount.svelte';

	export let mode: DeskMode;
	// The disarmed pool can show history and market data without giving this
	// desk any ability to trade, change position caps or manage old legs.
	export let observerNetwork: Venue | null = null;
	$: readOnly = mode === 'live' && observerNetwork !== null;

	const STORAGE_KEY = mode === 'live' ? 'forven.live.selectedSessionId' : 'forven.paper.selectedSessionId';
	const SIDE_TABS: Array<[SideTab, string]> = [['position', 'Position'], ['why', 'Why'], ['expect', 'Performance'], ['details', 'Details']];
	const BLOT_TABS: BlotTab[] = ['positions', 'orders', 'strategies', 'decisions', 'fills', 'performance', 'risk'];

	let sessions: PaperTradingSession[] = [];
	$: liveRemainders = mode !== 'paper' ? [] : sessions.flatMap(session =>
		(session.positions?.length ? session.positions : session.position ? [session.position] : [])
			.filter(position => position.execution_type === 'live')
			.map(position => ({ position, strategy: session.strategy_id || session.id })));
	let fleet: LiveFleet | null = null;
	let probation: ProbationOverview | null = null;
	$: sharedPoolActive = mode === 'live' && (risk?.portfolio_budget_live?.allocator === 'pool' || probation?.shared_pool_active === true);
	$: probationById = sharedPoolActive ? new Map() : new Map((probation?.strategies ?? []).map((row) => [row.strategy_id, row]));
	let globalJournal = emptyJournal();
	let strategyJournal = emptyJournal();
	let globalJournalRequest = 0;
	let strategyJournalRequest = 0;
	$: journal = globalJournal.events;
	$: journalNote = journalNotice(globalJournal, clock);
	$: strategyNote = journalStrategy ? journalNotice(strategyJournal, clock) : 'Journal unavailable without a strategy ID.';
	let fills: DeskFill[] = [];
	let fillHistory: FillHistory = 'loading';
	let fillRequest = 0;
	let marketRequest = 0;
	let archivedDetailRequest = 0;
	let market: MarketContext | null = null;
	let jobs: SchedulerJobSummary[] = [];
	let equity: ForvenEquityHistory | null = null;
	let equityRequest = 0;
	let equityScope: string | null = null;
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
	let blotTab: BlotTab = linkTarget($page.url) === null ? 'positions' : 'strategies';
	let portfolioView = false;
	let controls = false;
	let visibleAttention: AttentionItem[] = [];
	$: if (!attention.length) visibleAttention = [];
	let filters = false;
	let riskPane: HTMLElement;
	let diagnostics: HTMLElement;
	let historyPane: HTMLElement;

	async function showSummary(view: 'portfolio' | 'positions' | 'risk' | 'execution'): Promise<void> {
		if (view === 'portfolio') portfolioView = true;
		if (view === 'positions') {
			blotTab = 'positions';
			blotScope = 'all';
		}
		if (view === 'execution') controls = true;
		await tick();
		const target = view === 'positions' ? blotter : view === 'risk' ? riskPane : view === 'portfolio' ? historyPane : diagnostics;
		target?.scrollIntoView?.({ block: 'nearest' });
	}
	let workspace: HTMLElement;
	let blotter: HTMLElement;
	let blotScope: BlotScope = 'all';
	let busy = false;
	type DeskConfirmation = ConfirmSpec & { increasesExposure?: boolean; requiresMark?: boolean };
	let confirmSpec: (DeskConfirmation & { expiresAt: number; target: string }) | null = null;
	let confirmBusy = false;
	let clock = Date.now();
	let rowsNow = Date.now();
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
	let refreshAccount = false;

	$: fresh = statusAt > 0 && clock - statusAt < 45_000;
	$: observerMismatch = readOnly && fresh && !!verifiedDashboard &&
		(liveNetwork(verifiedDashboard) !== observerNetwork || verifiedDashboard.account?.source !== 'exchange');
	$: dash = mode === 'paper' ? $forvenDashboard : fresh && !observerMismatch ? verifiedDashboard : null;
	$: risk = mode === 'paper' ? $forvenRisk : fresh && !observerMismatch ? verifiedRisk : null;
	$: network = liveNetwork(dash);
	$: networkLabel = exchangeLabel(observerNetwork ?? network);
	$: sessionStale = sessionsLoaded && clock - sessionsAt >= 45_000;
	$: unavailable = !!loadError || sessionStale || !sessionsLoaded ||
		(mode === 'live' && (!network || !risk || !dash));
	$: statsMap = statsByStrategy(fills);
	$: prices = dashboardMarks(verifiedDashboard, $forvenLivePrices, $forvenWsConnected, clock);
	$: rows = sortRows(buildRows({ mode, sessions, fleet, stats: statsMap, fillHistory, prices, sliceUsd, now: rowsNow }));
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
	$: showPortfolioRisk = mode === 'live' || rows.length > 0 || portfolioView;
	$: selectedSid = selected?.sid ?? null;
	$: expectations = Object.fromEntries(rows.map((row) => [row.sid, row.expectation]));
	$: sessionBlocks = Object.fromEntries(
		rows.filter((row) => row.session.status === 'blocked' && row.session.blocked_reason).map((row) => [row.sid, String(row.session.blocked_reason)])
	);
	$: rechecks = Object.fromEntries(rows.flatMap(({ sid, session }) =>
		mode === 'paper' && session.paper_revalidation ? [[sid, session.paper_revalidation] as const] : []
	));
	$: attention = buildAttention({ mode, readOnly, dashboard: dash, risk, fleet, journal, expectations, sessionBlocks, rechecks, now: rowsNow })
		// The desk notice and expanded status line already show the trading block.
		.filter(item => item.id !== 'trading');
	// A session name is a display fallback, never a verified journal identity.
	$: journalId = selected?.session.strategy_id || (selected?.session.id.startsWith('compat:strategy:') ? selectedSid : null);
	$: journalStrategy = (sideTab === 'why' && !portfolioView) || (blotTab === 'decisions' && blotScope === 'strategy') ? journalId : null;
	$: void changeJournalStrategy(journalStrategy);
	$: selectedRefusals = selectedSid ? journal.filter((event) => event.strategy_id === selectedSid && (event.kind === 'entry_refused' || event.kind === 'exit_refused')) : [];
	$: allLegs = rows.flatMap((row) => row.legs.map((leg, index) => ({ leg, math: row.legMath[index] })));
	$: openPnl = rows.some(row => row.openPnl === null) ? null : rows.reduce((sum, row) => sum + (row.openPnl ?? 0), 0);
	$: confirmedLegs = allLegs.filter(entry => !entry.leg.entryUnconfirmed);
	$: openLong = confirmedLegs.filter(entry => entry.leg.side === 'long').length;
	$: openShort = confirmedLegs.filter(entry => entry.leg.side === 'short').length;
	$: accountMismatch = mode === 'live' && sessions.some(s =>
		(s.account_network && s.account_network !== network) ||
		(s.account_scope && dash?.account?.account_scope && s.account_scope !== dash.account.account_scope));
	$: realized = realizedCurve(rows);
	$: exposure = unavailable || accountMismatch ? null : exposureOf(rows);
	$: riskAtStops = exposure?.toStops ?? null;
	$: selectedWarning = selected ? reconciliationWarning(selected.session) : null;
	$: maxBookRiskPct = mode !== 'paper' || !portfolioView || !exposure ? null : rows.reduce<number | null>((max, row) => {
		const capital = num(row.session.capital);
		if (!capital || !row.legs.length) return max;
		const atStops = exposureOf([row])?.toStops;
		if (atStops == null) return max;
		const pct = (atStops / capital) * 100;
		return max === null || pct > max ? pct : max;
	}, null);
	$: selectedMarket = selected ? market?.assets?.[selected.asset] ?? null : null;
	$: selectedLivePrice = selected && $forvenWsConnected ? livePrice($forvenLivePrices, selected.session.symbol) : null;
	$: budget = risk?.portfolio_budget_live ?? null;
	$: sliceUsd = readOnly ? null : num(budget?.capital_slice?.slice_usd);
	$: profile = (selected?.session.decision_params ?? selected?.session.params ?? {}).execution_profile as Record<string, unknown> | undefined;
	$: ticketEquity = mode === 'live' ? exchangeEquity(dash, clock) : num(selected?.session.capital);
	$: ticketLimits = mode === 'live' ? orderLimits(risk) : undefined;
	$: policy = readOnly ? false : accountPolicy(dash, risk);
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

	function accessDenied(error: unknown): boolean {
		return error instanceof ApiError && [401, 403].includes(error.status);
	}

	function marketAssets(rows: PaperTradingSession[]): string[] {
		return [...new Set(rows.map(session => String(session.symbol ?? '').toUpperCase().split(/[/:_-]/)[0]).filter(Boolean))].sort();
	}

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
			if (next.some(row => row.compat_kind && row.compat_kind !== (mode === 'live' ? 'deployed' : 'paper'))) {
				throw new Error('Session data belongs to the wrong trading desk. Refresh to try again.');
			}
			clock = Date.now();
			sessionsAt = requestedAt;
			const marketChanged = marketAssets(next).join() !== marketAssets(sessions).join();
			sessions = next;
			loadError = null;
			rowsNow = Date.now();
			sessionsLoaded = true;
			if (marketChanged) void loadMarket();
		} catch (error) {
			if (request !== sessionRequest || busy) return;
			if (accessDenied(error)) {
				sessions = [];
				marketRequest++;
				market = null;
			}
			loadError = error instanceof Error ? error.message : 'Could not load the strategies.';
		}
	}

	async function loadStatus(): Promise<void> {
		const seq = ++statusSeq;
		const requestedAt = Date.now();
		const priorDashboard = $forvenDashboard;
		const priorRisk = $forvenRisk;
		const [d, r] = await Promise.allSettled([getForvenDashboard(), getForvenRisk()]);
		if (seq !== statusSeq) return;
		clock = Date.now();
		verifiedDashboard = d.status === 'fulfilled' ? d.value : null;
		verifiedRisk = r.status === 'fulfilled' ? r.value : null;
		statusAt = requestedAt;
		if ($forvenDashboard === priorDashboard) forvenDashboard.set(clock - requestedAt < 45_000 ? verifiedDashboard : null);
		if ($forvenRisk === priorRisk) forvenRisk.set(clock - requestedAt < 45_000 ? verifiedRisk : null);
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
		} catch (error) {
			if (seq === fleetSeq) {
				fleetFailed = true;
				if (accessDenied(error)) fleet = null;
			}
		} finally {
			if (seq === fleetSeq) fleetAttempted = true;
		}
	}

	async function changeJournalStrategy(sid: string | null): Promise<void> {
		strategyJournal = emptyJournal();
		strategyJournalRequest++;
		if (sid) await loadStrategyJournal(sid);
	}

	async function loadStrategyJournal(sid: string): Promise<void> {
		const request = ++strategyJournalRequest;
		const next = await readJournal(mode, sid, strategyJournal);
		if (request === strategyJournalRequest) strategyJournal = next;
	}

	async function loadGlobalJournal(): Promise<void> {
		const request = ++globalJournalRequest;
		const next = await readJournal(mode, null, globalJournal);
		if (request === globalJournalRequest) globalJournal = next;
	}

	async function loadJournal(): Promise<void> {
		await Promise.all([loadGlobalJournal(), journalStrategy ? loadStrategyJournal(journalStrategy) : null]);
	}

	async function loadFills(): Promise<void> {
		const request = ++fillRequest;
		try {
			const result = await getDeskFills(mode, 1000);
			if (request !== fillRequest) return;
			fills = result.fills;
			fillHistory = result.truncated ? 'truncated' : 'complete';
		} catch (error) {
			// Keep the last records visible while suspending current performance claims.
			if (request === fillRequest) {
				fillHistory = 'unavailable';
				if (accessDenied(error)) fills = [];
			}
		}
	}

	async function loadMarket(): Promise<void> {
		const request = ++marketRequest;
		const assets = marketAssets(sessions);
		if (!assets.length) { market = null; return; }
		try {
			const next = await getMarketContext(assets, 72);
			if (request === marketRequest) market = next;
		} catch (error) {
			if (request === marketRequest && accessDenied(error)) market = null;
		}
	}

	async function loadSlow(): Promise<void> {
		const tasks: Array<Promise<unknown>> = [loadJournal(), loadFills(), loadMarket()];
		tasks.push(getSchedulerJobs().then((result) => { jobs = result; }).catch(() => undefined));
		if (mode === 'live' && (portfolioView || blotTab === 'performance')) tasks.push(loadEquity());
		if (mode === 'live') tasks.push(getProbationOverview().then((result) => { probation = result; }).catch(() => undefined));
		await Promise.allSettled(tasks);
	}

	$: accountKey = mode === 'live' && network && dash && !accountMismatch && !unavailable
		? JSON.stringify([network, dash.account?.account_scope, dash.account?.source]) : null;
	$: if (accountKey !== equityScope) {
		equityScope = accountKey;
		equityRequest++;
		equity = null;
	}
	$: if (accountKey && (portfolioView || blotTab === 'performance')) void loadEquity();

	async function loadEquity(): Promise<void> {
		if (!accountKey) return;
		const request = ++equityRequest;
		try {
			const history = await getForvenEquityHistory();
			if (request === equityRequest) equity = history;
		} catch {
			if (request === equityRequest) equity = null;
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
		const request = ++archivedDetailRequest;
		portfolioView = false;
		leaveLink();
		archivedDetail = { strategy, events: [] };
		archivedDetailLoading = true;
		try {
			const detail = await getLifecycleStrategy(strategy.id);
			if (request === archivedDetailRequest && archivedDetail?.strategy.id === strategy.id) {
				archivedDetail = { strategy: detail.strategy, events: detail.events };
			}
		} catch (error) {
			if (request === archivedDetailRequest && archivedDetail?.strategy.id === strategy.id) {
				actionError = error instanceof Error ? error.message : 'Could not load that strategy.';
			}
		} finally {
			if (request === archivedDetailRequest) archivedDetailLoading = false;
		}
	}

	$: if (railFilter === 'archived' && mode === 'paper') void loadArchived();
	// Only an ordinary entry can fall back to the first row. Wait for the
	// scorecard so a blocked strategy retains its usual priority.
	$: if (!initialPicked && sessionsLoaded && fleetAttempted && rows.length) {
		initialPicked = true;
		chosenId = defaultSession(rows.map((row) => row.session.id));
	}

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

	async function selectSession(id: string, tab?: SideTab): Promise<void> {
		const candidates = sessions.filter((session) => session.id === id);
		if (candidates.length !== 1 || !id.trim()) return;
		// A deliberate choice must survive history navigation and reload even
		// if the session later disappears or its id is reused by another strategy.
		const url = new URL($page.url);
		if (tab) sideTab = tab;
		url.searchParams.set('select', id);
		url.searchParams.set('deskStrategy', candidates[0].strategy_id ?? '');
		if (url.href !== $page.url.href) {
			if (!confirmBusy && selectedId !== id) confirmSpec = null;
			await goto(url, { noScroll: true, keepFocus: true, state: $page.state });
		}
		archivedDetail = null;
		portfolioView = false;
		if (railFilter === 'archived') railFilter = 'all';
		writeStored(id);
	}

	async function reviewBlotterClose(id: string): Promise<void> {
		const before = rows.find(row => row.session.id === id);
		if (!before) return;
		const target = actionTarget(before);
		await selectSession(id, 'position');
		await tick();
		if (selectedId === id && actionTarget(selected) === target) positionAction(id, { kind: 'close' });
	}

	async function chooseSession(id: string): Promise<void> {
		await selectSession(id, 'position');
		await tick();
		workspace?.scrollIntoView?.({ block: 'nearest' });
	}

	async function openLog(): Promise<void> {
		blotTab = 'decisions';
		blotScope = 'strategy';
		await tick();
		blotter?.scrollIntoView?.({ block: 'start' });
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

	function handleTradeEvent(event: Event): void {
		const detail = (event as CustomEvent<Record<string, unknown>>).detail;
		const type = String(detail?.event ?? detail?.type ?? '');
		// Worker progress can arrive faster than a session read finishes.
		if (type.startsWith('task_') || type === 'mcp_session_opened') return;
		if (type === 'risk_alert' || type.startsWith('kill_switch_')) refreshAccount = true;
		if (eventTimer) return;
		eventTimer = setTimeout(() => {
			eventTimer = null;
			if (refreshAccount) {
				refreshAccount = false;
				void loadStatus();
			}
			void Promise.allSettled([loadSessions(), loadFills(), loadJournal(), loadFleet()]);
			chartRefresh += 1;
		}, 900);
	}

	// ---- actions ----

	function updateSession(next: PaperTradingSession): void {
		sessions = sessions.map((session) => (session.id === next.id ? next : session));
		rowsNow = Date.now();
	}

	async function runAction(label: DeskAction, fn: () => Promise<PaperTradingSession>, notice: string, expected?: PositionChange): Promise<void> {
		if (readOnly || busy || !selected) return;
		const before = selected.session;
		++sessionRequest;
		busy = true;
		actionError = null;
		actionNotice = null;
		try {
			const result = await fn();
			const warning = actionWarning(label, before, result, expected);
			if (warning) {
				// An incomplete receipt is not evidence of a flat position.
				sessionsAt = 0;
				if (sameDeskSession(before, result) && (result.position || result.positions?.length)) updateSession(result);
				actionError = warning;
			} else {
				updateSession(result);
				actionNotice = notice;
			}
		} catch (error) {
			sessionsAt = 0;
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
		|| (confirmSpec.requiresMark && selected?.mark == null)
		|| unavailable || sessionNetworkMismatch || confirmScope !== reviewScope || (mode === 'live' && confirmNetwork !== network) || (mode === 'live' && confirmSpec.increasesExposure && (gatesBlocking.length || confirmBudget !== budgetKey)))) {
		confirmSpec = null;
		actionError = 'The strategy, position or account status changed. Review it again before confirming.';
	}

	function openConfirm(row: DeskRow, spec: DeskConfirmation): void {
		if (readOnly || unavailable || !reviewScope || row.session.id !== selected?.session.id || (mode === 'live' && row.session.account_network && row.session.account_network !== network)
			|| (spec.increasesExposure && gatesBlocking.length) || (spec.requiresMark && row.mark === null)) {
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
		if (readOnly || !confirmSpec || confirmBusy || archivedDetail || actionTarget(selected) !== confirmSpec.target) return;
		if (Date.now() >= confirmSpec.expiresAt) return expireReview();
		if (unavailable || confirmScope !== reviewScope || (mode === 'live' && (network !== confirmNetwork || Date.now() - statusAt >= 45_000))
			|| Date.now() - sessionsAt >= 45_000
			|| (confirmSpec.requiresMark && livePrice(
				dashboardMarks(verifiedDashboard, $forvenLivePrices, $forvenWsConnected, Date.now()), selected?.session.symbol,
			) === null)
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
					run: () => runAction('Auto-management', () => setPaperAutoManagement(sessionId, paused, confirmScope, review),
						paused ? `${row.sid} is yours to manage.` : `${row.sid} is back under the strategy.`, { manual_pause: paused }),
				});
				break;
			}
			case 'breakeven':
			case 'setStop':
			case 'clearStop': {
				const price = action.kind === 'breakeven' ? leg.entry : action.kind === 'setStop' ? action.price : null;
				if (price === undefined || (price === null && mode === 'live')) return;
				const signed = (stop: number | null) => stop === null ? 'No stop' : fmtUsd(stopPnlUsd(leg, math ?? null, stop), { signed: true });
				openConfirm(row, {
					title: price === null ? 'Remove the stop' : action.kind === 'breakeven' ? 'Move the stop to entry' : 'Move the stop',
					warn: liveWarn(mode === 'live' ? 'This replaces the resting stop order on Hyperliquid.'
						: price === null ? 'The simulated position will have no protective stop.' : 'The simulated stop changes.'),
					rows: [
						['Strategy', `${row.sid} · ${row.name}`],
						['Position', `${cap1(mode)} · ${label}`],
						['Stop', `${leg.stop === null ? 'None' : fmtPx(leg.stop)} → ${price === null ? 'None' : fmtPx(price)}`],
						['Estimated P&L at stop', `${signed(leg.stop)} → ${signed(price)}`],
						['Estimate basis', mode === 'live' ? 'From entry, before fees, funding and slippage.' : 'Includes costs already in paper P&L. Excludes exit fees and slippage.'],
					],
					cta: price !== null ? 'Move stop' : 'Remove stop',
					danger: price === null,
					run: () => runAction('Stop change', () => adjustPaperStopLoss(sessionId, price, confirmScope, review),
						price !== null ? `Stop set to ${fmtPx(price)} on ${row.sid}.` : `Stop removed on ${row.sid}.`, { stop_loss_price: price }),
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
					run: () => runAction('Target change', () => adjustPaperTakeProfit(sessionId, price, confirmScope, review),
						price !== null ? `Target set to ${fmtPx(price)} on ${row.sid}.` : `Target removed on ${row.sid}.`, { take_profit_price: price }),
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
			requiresMark: true,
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
			run: () => runAction('Open', () => openManualPaperPosition(row.session.id, options, confirmScope),
				`Opened ${review.direction} ${row.asset} on ${row.sid}.`, { side: review.direction }),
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

	function onShortcut(event: KeyboardEvent): void {
		if (confirmSpec || event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
		if (event.target !== document.activeElement || !(event.target instanceof HTMLElement) || !blotter?.contains(event.target)) return;
		const row = event.target;
		const inRow = row.hasAttribute('data-session-id');
		if (!inRow && row.getAttribute('role') !== 'tab') return;
		if (inRow && ['ArrowDown', 'j', 'ArrowUp', 'k'].includes(event.key)) {
			const next = event.key === 'ArrowDown' || event.key === 'j' ? row.nextElementSibling : row.previousElementSibling;
			if (next instanceof HTMLElement && next.dataset.sessionId) {
				next.focus();
				void selectSession(next.dataset.sessionId);
			}
		} else if (inRow && ['1', '2', '3', '4'].includes(event.key)) {
			sideTab = SIDE_TABS[Number(event.key) - 1][0];
		} else if (event.key === ']' || event.key === '[' || (!inRow && ['ArrowRight', 'ArrowLeft'].includes(event.key))) {
			const at = BLOT_TABS.indexOf((row.dataset.tab as BlotTab) ?? blotTab);
			blotTab = BLOT_TABS[(at + (event.key === ']' || event.key === 'ArrowRight' ? 1 : BLOT_TABS.length - 1)) % BLOT_TABS.length];
			void tick().then(() => blotter?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus());
		} else if (event.key === 'a' && selectedId) {
			blotScope = blotScope === 'all' ? 'strategy' : 'all';
		} else return;
		event.preventDefault();
	}

	// ---- lifecycle ----

	onMount(() => {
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
		void Promise.allSettled([loadFast(), loadFleet(), loadJournal()]);
	}

	onDestroy(() => {
		globalJournalRequest++;
		strategyJournalRequest++;
		statusSeq++;
		sessionRequest++;
		fleetSeq++;
		fillRequest++;
		marketRequest++;
		archivedDetailRequest++;
		stopTimers.forEach((stop) => stop());
		if (clockTimer) clearInterval(clockTimer);
		if (eventTimer) clearTimeout(eventTimer);
		if (typeof window !== 'undefined') {
			window.removeEventListener('forven:event', handleTradeEvent);
			window.removeEventListener('forven:reconnected', onVisible);
			window.removeEventListener('forven:select-session', handleSelectEvent);
			document.removeEventListener('visibilitychange', onVisible);
		}
	});

	const panelTabs: Array<[SideTab, string]> = [['position', 'Position'], ['why', 'Strategy'], ['details', 'Execution']];
</script>

<div class="flex h-full min-h-0 flex-col overflow-hidden bg-sc-bg" data-testid={`trading-desk-${mode}`}>
	<div class="desk-page min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
		<div class="desk mx-auto grid max-w-[1440px] grid-cols-1 text-sc-ink">
			<header class="heading">
				<div class="brand">
					<h1>{mode === 'live' ? 'Live trades' : 'Paper trades'}</h1>
					<span class="environment" class:live={mode === 'live'}>{mode === 'live' ? networkLabel : 'Simulation'}{readOnly ? ' · Read only' : ''}</span>
				</div>
				<div class="tools">
					<div class="views" role="group" aria-label="Desk view">
						<button type="button" aria-pressed={!portfolioView} on:click={() => portfolioView = false}>
							<DeskIcon name="pulse" /> Trading desk
						</button>
						<button type="button" aria-pressed={portfolioView} on:click={() => portfolioView = true}>
							<DeskIcon name="bars" /> Portfolio
						</button>
					</div>
					<a class="desk-outline" href={`/pnl-calendar?scope=${mode}`}>
						<DeskIcon name="clock" size={15} /> P&amp;L calendar
					</a>
					<button type="button" class="desk-outline" aria-controls="desk-controls" aria-expanded={controls} on:click={() => controls = !controls}>
						<DeskIcon name="filter" size={15} /> Desk controls
					</button>
					{#if mode === 'live' && !readOnly}
						<button type="button" class="desk-outline power" aria-label="Review emergency halt" title="Review emergency halt" on:click={() => reviewHalt(dash)}><DeskIcon name="power" size={17} /></button>
					{:else}
						<a class="desk-outline" aria-label="Review {mode} risk" title="Review {mode} risk" href={`/risk?scope=${mode}`}><DeskIcon name="shield" size={17} /></a>
					{/if}
				</div>
			</header>

			{#if liveRemainders.length}
				<div role="alert" class="rounded border border-red-800 bg-red-950/20 p-3 text-sm text-red-300" data-testid="live-remainder">
					{#each liveRemainders as { position, strategy }}
						<p>Live position recorded for {strategy} · {position.symbol} · {position.side} {fmtQty(position.size)} · {position.id}</p>
					{/each}
					These positions are excluded from the simulation. Check the exchange and <a class="underline" href="/all-trades">All Trades</a> before acting.
				</div>
			{/if}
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

			{#if !readOnly && (budget?.ceiling_error || selected?.session.ceiling_error)}
				<p role="alert" class="rounded border border-red-800 bg-red-950/20 p-3 text-red-300">
					{budget?.ceiling_error || selected?.session.ceiling_error} <a class="underline" href="/risk?scope=live">Review Risk</a>
				</p>
			{/if}
			{#if mode === 'live' && !readOnly}
				{#if sessionNetworkMismatch && !unavailable}
					<div role="status" class="text-sm text-amber-300">The strategy and dashboard report different networks. <button class="underline" on:click={() => void loadFast()}>Refresh</button></div>
				{:else if selected && !reviewScope && !unavailable}
					<div role="status" class="text-sm text-amber-300">Waiting for the strategy and dashboard to confirm the same wallet. <button class="underline" on:click={() => void loadFast()}>Refresh</button></div>
				{:else if dash?.account?.degraded}
					<div role="status" class="text-sm text-amber-300">Wallet data is incomplete. New orders need a current balance.</div>
				{/if}
			{/if}
			{#if accountMismatch && !unavailable && !sessionNetworkMismatch}
				<div role="status" class="text-sm text-amber-300">Portfolio totals unavailable. Some strategies report a different network or wallet.</div>
			{/if}
			{#if unavailable || fleetFailed}
				<div role="status" class="text-sm text-amber-300">{#if observerMismatch}Account metrics hidden. The dashboard could not verify the exchange network and wallet source.{:else if !statusAt && !loadError && !fleetFailed}Checking account and strategy data…{:else}Some account or strategy data is unavailable.{/if}
					{#if mode === 'live' && statusAt && !fresh}Account data last requested at {new Date(statusAt).toLocaleTimeString()}. {/if}
					{#if (sessionStale || loadError) && sessionsAt}Sessions last checked at {new Date(sessionsAt).toLocaleTimeString()}. {/if}
					{#if fleetFailed && lastFleetAt}Strategy scores last updated {new Date(lastFleetAt).toLocaleTimeString()}.{/if} <button class="underline" on:click={() => { void loadFast(); void loadFleet(); }}>Retry</button></div>
			{/if}
			{#if !portfolioView && showPortfolioRisk && sessionsLoaded && ((!unavailable && !fleetFailed) || (readOnly && !sessionStale && !loadError && dash && !observerMismatch))}
				<DeskAccountStrip
					compact
					on:inspect={event => showSummary(event.detail)}
					stops={exposure?.stops ?? null}
					history={fillHistory === 'complete' && !fleetFailed && !accountMismatch ? realized : []}
					{mode} {readOnly} dashboard={dash} {risk} fleet={fleetFailed ? null : fleet}
					{sessions} incompleteBooks={rows.some((row) => row.stats.net === null)}
					openPnl={exposure ? openPnl : null}
					openLegs={confirmedLegs.length}
					pendingEntries={allLegs.length - confirmedLegs.length}
					{openLong} {openShort} {riskAtStops} {maxBookRiskPct} now={clock}
				/>
			{/if}
			{#if !controls && (visibleAttention.length || (mode === 'live' && !unavailable && gatesBlocking.length))}
				<button type="button" class="notice" on:click={() => controls = true}>
					{#if mode === 'live' && !unavailable && gatesBlocking.length}
						{#if readOnly}Order submission disabled{#if dash?.trading_reason} · {dash.trading_reason}{/if}
						{:else if policy === false}{dash?.trading_reason || 'Trading blocked'}
						{:else}{policy === null ? 'Account checks incomplete' : gatesBlocking[0]}{/if}
					{/if}
					{#if visibleAttention.length}<span>{visibleAttention.length} need attention · {visibleAttention[0].title}</span>{/if}
					<DeskIcon name="right" size={14} />
				</button>
			{/if}
			<div id="desk-controls" bind:this={diagnostics} class="diagnostics" class:open={controls}>
				<div hidden={!controls && !(mode === 'live' && unavailable)}>
					<DeskStatusLine {mode} {readOnly} dashboard={dash} {policy} accountBlocked={gatesBlocking.length > 0} {jobs} wsConnected={$forvenWsConnected} now={clock} />
				</div>
				{#if readOnly && observerNetwork}
					<section class={controls ? 'grid min-w-0 gap-3 rounded-md border border-sc-line bg-sc-panel px-3 py-2 text-[13px] text-sc-ink2' : 'contents'} data-testid="pilot-monitor" aria-label="Exchange account">
						<ExchangeAccount network={observerNetwork} desk compact alertsOnly={!controls} />
					</section>
				{:else if mode === 'live'}
					<PortfolioBudgetStrip compact {network} shared={sharedPoolActive} alertsOnly={!controls} />
				{/if}
				<div class="control-details" hidden={!controls}>
					{#if mode === 'live' && !readOnly}
						<div class="flex flex-wrap items-center gap-x-3 text-xs">
							<div class="min-w-0 flex-1 basis-96"><DeskSlots accountPool={sharedPoolActive ? (budget?.available === false ? null : budget?.shared_pool ?? null) : undefined} /></div>
							<a class="inline-flex min-h-10 items-center text-sc-accent hover:underline" href="/risk?scope=live&portfolio=pool#portfolio">Check shared capital →</a>
						</div>
					{/if}
					{#if !sharedPoolActive && readOnly && probation?.strategies.length}
						<details class="min-w-0 rounded-md border border-sc-line bg-sc-panel px-3 text-[12.5px]">
							<summary class="cursor-pointer py-2 text-sc-ink2">
								<b class="text-sc-ink">Probation history</b> · {probation.strategies.length} strategies
								{#if probation.strategies.some(p => p.verdict==='failed')}
									<span class="ml-2 text-orange-300">{probation.strategies.filter(p => p.verdict==='failed').length} failed</span>
								{/if}
							</summary>
							<DeskProbation overview={probation} historical />
						</details>
					{:else if mode === 'live' && !readOnly && !sharedPoolActive}
						<DeskProbation overview={probation} />
					{/if}

					{#if attention.length}
						<DeskAttention {mode} items={attention} bind:visible={visibleAttention} on:show={(event) => showAttention(event.detail.strategyId, event.detail.tab)} />
					{/if}
					{#if portfolioView && sessionsLoaded && !unavailable && !fleetFailed}
						<DeskAccountStrip {mode} {readOnly} dashboard={dash} {risk} {fleet} {sessions}
							incompleteBooks={rows.some(row => row.stats.net === null)} openPnl={exposure ? openPnl : null}
							openLegs={confirmedLegs.length} pendingEntries={allLegs.length - confirmedLegs.length}
							{openLong} {openShort} {riskAtStops} {maxBookRiskPct} now={clock} />
					{/if}
					<div class="flex flex-wrap gap-4 text-xs text-sc-ink3">
						<a href="/all-trades">All trades →</a>
						<a href={`/risk?scope=${mode}`}>Risk settings →</a>
						{#if mode === 'paper'}<a href="/risk?scope=live&portfolio=pool#pool-paper">Paper requirements and sizing →</a>{/if}
						<span>On strategy rows · ↑ ↓ or J K to select · 1–4 details · [ ] tabs · A scope</span>
					</div>
				</div>
			</div>
			{#if !portfolioView}
				<div class="workspace focus" class:single={!selected || !!archivedDetail} bind:this={workspace}>
					{#if selected && !archivedDetail}
						<DeskChart
							session={selected.session}
							{rows}
							on:select={(event) => chooseSession(event.detail)}
							on:log={openLog}
							name={selected.name}
							latest={journal.find(event => event.strategy_id === selectedSid)}
							legs={selected.legs.filter(leg => !leg.entryUnconfirmed && legAsset(leg, selected.asset) === selected.asset)}
							refusals={selectedRefusals}
							market={selectedMarket}
							asset={selected.asset}
							livePrice={selectedLivePrice}
							mark={selected.mark}
							refreshToken={chartRefresh}
							now={clock}
							bind:atr={chartAtr}
						/>
					{:else if !archivedDetail}
						<section class="empty grid justify-items-center gap-2 rounded-xl border border-sc-line bg-sc-panel px-4 py-6 text-center text-[13px] text-sc-ink2 [overflow-wrap:anywhere]">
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
							{:else if rows.length && !initialPicked}
								<span role="status">Loading strategy scores…</span>
							{:else if rows.length}
								The selected session is no longer available. Select a strategy from the list.
							{:else}
								<div class="empty-symbol"><DeskIcon name="pulse" size={24} /></div>
								<h2 class="text-lg font-semibold text-sc-ink">{mode === 'live' ? 'No deployed strategies.' : 'No paper strategies yet.'}</h2>
								<p class="max-w-sm">{mode === 'live' ? 'Strategies appear here once deployed. Check the account separately for exchange exposure.' : 'Strategies appear here when they reach paper trading after validation.'}</p>
								<a class="empty-action" href={mode === 'live' ? '/paper-trades' : '/lab'}>{mode === 'live' ? 'Review paper strategies' : 'Review strategies in The Forge'} <DeskIcon name="arrow" /></a>
							{/if}
						</section>
					{/if}

					{#if archivedDetail || selected}
					<aside bind:this={strategyPanel} class="manager flex min-w-0 flex-col overflow-hidden rounded-xl border border-sc-line bg-sc-panel" aria-label="Strategy panel">
						{#if archivedDetail}
							<div class="border-b border-sc-line px-3 py-2 text-[13px] font-semibold text-sc-ink">Archived</div>
							<div class="manager-body grid content-start gap-3 overflow-y-auto p-3">
								<DeskArchivedPanel strategy={archivedDetail.strategy} events={archivedDetail.events} loading={archivedDetailLoading} />
							</div>
						{:else if selected}
							<div class="panel-tabs" role="tablist" aria-label="Strategy panel">
								{#each panelTabs as [key, text]}
									<button type="button" role="tab" aria-selected={sideTab === key || (sideTab === 'expect' && key === 'why')} on:click={() => sideTab = key}>{text}</button>
								{/each}
							</div>
							<div class="manager-body grid content-start gap-3 overflow-y-auto">
								{#if sideTab === 'why' || sideTab === 'expect'}
									<div class="flex gap-4 text-[13px] text-sc-ink3">
										<button type="button" aria-pressed={sideTab === 'why'} class="aria-pressed:text-sc-accent" on:click={() => sideTab = 'why'}>Why</button>
										<button type="button" aria-pressed={sideTab === 'expect'} class="aria-pressed:text-sc-accent" on:click={() => sideTab = 'expect'}>Performance</button>
									</div>
								{/if}
								{#if sideTab === 'position'}
									{#if selected.legs.length}
										{#each selected.legs as leg, index (`${selectedId}:${leg.id || index}`)}
											<DeskPositionCard
												{readOnly}
												{mode}
												{leg}
												math={selected.legMath[index]}
												sessionWarning={leg.primary ? selectedWarning : null}
												exitPending={leg.primary && selected.session.pending_close_reconcile === true}
												asset={legAsset(leg, selected.asset)}
												timeframe={selected.timeframe}
												leverage={num(selected.session.leverage) ?? 1}
												market={market?.assets?.[legAsset(leg, selected.asset)] ?? null}
												busy={readOnly || busy || unavailable || sessionNetworkMismatch}
												legIndex={index}
												legCount={selected.legs.length}
												on:action={(event) => selected && positionAction(selected.session.id, event.detail)}
											/>
										{/each}
									{:else if selectedWarning || selected.session.position || selected.session.positions?.length}
										<p role="alert" class="rounded-md border border-amber-700 p-3 text-amber-300">
											{selectedWarning || 'Incomplete position. Refresh the desk and verify exposure before trading.'}
										</p>
									{:else if readOnly}
										<div class="grid gap-1 rounded-md border border-sc-line bg-sc-panel2 px-3 py-2.5">
											<span class="font-semibold text-sc-ink">{selected.sid} · {unavailable || sessionNetworkMismatch ? 'Position unverified' : 'No open strategy position'}</span>
											<span class="text-[12px] text-sc-ink3">{selected.session.symbol} · {selected.timeframe} · Read only</span>
										</div>
										<DeskStrategyPerformance {mode} {readOnly} row={selected} />
									{:else}
										<div class="grid gap-2 py-6 text-center">
											<h2 class="text-base font-semibold">No open position</h2>
											<b class="text-xs text-sc-ink2">{selected.name} · {selected.sid}</b>
											<span class="text-[12px] text-sc-ink3">Watching for {selected.session.trade_mode === 'short_only' ? 'a short' : selected.session.trade_mode === 'long_only' ? 'a long' : 'a long or short'}. The strategy acts on {selected.timeframe} bar closes.</span>
										</div>
										{#key selected.session.id}
											<details class="ticket">
												<summary>Preview manual entry</summary>
											<DeskOrderTicket
												{mode}
												strategyId={selected.sid}
												asset={selected.asset}
												tradeMode={selected.session.trade_mode}
												price={selected.mark}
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
												busy={readOnly || busy || unavailable || sessionNetworkMismatch}
												on:review={(event) => reviewOrder(event.detail)}
											/>
											</details>
										{/key}
									{/if}
								{:else if sideTab === 'why'}
									<DeskWhyPanel {mode} {readOnly} row={selected} dashboard={dash} {risk} fleet={fleetFailed ? null : fleet}
										refusals={strategyJournal.events} journalNote={strategyNote} canRetry={!!journalStrategy && strategyJournal.state !== 'loading'} now={clock}
										on:retry={() => journalStrategy && loadStrategyJournal(journalStrategy)} />
								{:else if sideTab === 'expect'}
									<DeskStrategyPerformance {mode} {readOnly} row={selected} />
									<div class="mt-4 grid gap-2 border-t border-sc-line pt-3">
										<h4 class="text-[12.5px] font-semibold text-sc-ink">Against the backtest</h4>
										<DeskExpectationPanel {mode} {readOnly} row={selected} />
									</div>
								{:else}
									<DeskDetailsPanel {mode} {readOnly} row={selected} {sliceUsd} busy={readOnly || busy || unavailable || sessionNetworkMismatch} on:saveCeiling={(event) => saveCeiling(event.detail)} />
								{/if}
							</div>
						{/if}
					</aside>
					{/if}
				</div>

			{/if}

			<div class="workspace lower" class:single={!showPortfolioRisk} class:portfolio={portfolioView} bind:this={blotter}>
				<div class="book-stack">
					{#if portfolioView}
						<div class="min-w-0" bind:this={historyPane}>
							<DeskPortfolioHistory {mode} {exposure} openPnl={exposure ? openPnl : null} {realized} {equity} {fillHistory} unavailable={unavailable || accountMismatch || fleetFailed} now={rowsNow} />
						</div>
						<DeskEvidence />
					{/if}
					<DeskBlotter
						{readOnly}
						{mode}
						{network}
						{rows}
						{fills}
						{fillHistory}
						sessionsVerified={sessionsLoaded && !loadError && !sessionStale}
						journal={blotScope === 'strategy' ? strategyJournal.events : journal}
						journalNote={blotScope === 'strategy' ? strategyNote : journalNote}
						journalDays={JOURNAL_DAYS}
						canRetryJournal={blotScope === 'strategy' ? !!journalStrategy && strategyJournal.state !== 'loading' : globalJournal.state !== 'loading'}
						on:retryJournal={() => blotScope === 'strategy' && journalStrategy ? loadStrategyJournal(journalStrategy) : loadGlobalJournal()}
						fleet={fleetFailed ? null : fleet}
						{risk}
						{equity}
						{selectedSid}
						selectedSessionId={selectedId}
						bind:filters
						on:shortcut={(event) => onShortcut(event.detail)}
						tab={blotTab}
						scope={blotScope}
						busy={readOnly || busy || unavailable}
						now={rowsNow}
						on:tab={(event) => (blotTab = event.detail)}
						on:scope={(event) => (blotScope = event.detail)}
						on:select={(event) => chooseSession(event.detail)}
						on:close={(event) => void reviewBlotterClose(event.detail)}
					>
						<DeskStrategyRail
							{readOnly}
							{mode}
							{rows}
							fleet={fleetFailed ? null : fleet}
							selectedId={archivedDetail ? null : selectedId}
							showFilters={filters}
							on:shortcut={(event) => onShortcut(event.detail)}
							filter={railFilter}
							{archived}
							{archivedLoading}
							probation={probationById}
							selectedArchivedId={archivedDetail?.strategy.id ?? null}
							now={clock}
							on:select={(event) => chooseSession(event.detail)}
							on:filter={(event) => (railFilter = event.detail)}
							on:selectArchived={(event) => void openArchived(event.detail)}
						/>
					</DeskBlotter>
				</div>
				{#if showPortfolioRisk}
				<div class="book-stack" bind:this={riskPane}>
					<DeskPortfolioRisk {mode} book={exposure} {risk} {readOnly} />
					{#if portfolioView}
						<section class="activity rounded-xl border border-sc-line bg-sc-panel" aria-label="Recent activity">
							<div class="flex items-center justify-between">
								<h2 class="text-base font-semibold">Recent activity</h2>
								<button type="button" class="text-[13px] font-semibold text-sc-accent" on:click={() => { blotScope = 'all'; blotTab = 'decisions'; blotter?.querySelector('section[aria-label=Blotter]')?.scrollIntoView({block:'nearest'}); }}>View all</button>
							</div>
							{#if journalNote}
								<p role="status" class="mt-2 text-xs text-amber-300">{journalNote}
									{#if globalJournal.state !== 'loading'}<button type="button" class="underline" on:click={loadGlobalJournal}>Retry</button>{/if}
								</p>
							{/if}
							{#each journal.slice(0,5) as event}
								{@const targets = rows.filter(row => row.sid === event.strategy_id)}
								<button class="event" type="button" disabled={targets.length !== 1} on:click={() => chooseSession(targets[0].session.id)}>
									<DeskIcon name={event.kind.includes('refused') ? 'blocked' : event.kind === 'opened' ? 'rise' : 'clock'} />
									<span><b>{event.asset || event.strategy_id} · {cap1(event.kind.replace(/_/g,' '))}</b><small>{targets[0]?.name || event.strategy_id}</small></span>
									<small>{fmtTime(event.at)}</small>
								</button>
							{:else}
								{#if !journalNote}<p class="mt-5 text-sm text-sc-ink3">No recent events.</p>{/if}
							{/each}
						</section>
					{/if}
				</div>
				{/if}
			</div>
			<footer>
				<button type="button" on:click={() => showSummary('execution')}><DeskIcon name="bars" size={14} /> {mode === 'paper' ? 'Paper books' : 'Hyperliquid'} · {readOnly ? 'Read only' : mode === 'paper' ? 'Simulation' : sharedPoolActive ? 'Shared pool' : networkLabel} · {$forvenWsConnected ? 'Streaming' : 'Polling'}</button>
				<a href="/all-trades">All trades</a>
				<a href={`/risk?scope=${mode}`}><DeskIcon name="shield" size={14} /> Risk</a>
			</footer>
		</div>
	</div>
</div>

{#if confirmSpec && !readOnly}
	<DeskConfirmDialog spec={confirmSpec} busy={confirmBusy} live={mode === 'live'} on:cancel={() => { if (!confirmBusy) confirmSpec = null; }} on:confirm={confirmNow} />
{/if}

<style>
	.desk-page { padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 36px; }
	.desk {
		container: desk / inline-size;
		gap: 15px;
		--pad: clamp(14px,1.4vw,21px);
		--line: #253146;
		--desk-accent: #8dbfff;
		--desk-selected: #192b41;
		--gain: #59dabc;
		--loss: #ff94a1;
		--muted: #a4b5cc;
		font-size: 14px;
		line-height: 1.45;
		color:var(--text-primary);
		font-variant-numeric:tabular-nums;
	}
	.heading, .brand, .tools, .tools > *, .views button, footer, footer > *, .notice { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
	.heading { justify-content: space-between; gap: 12px; }
	.brand { min-width: 0; }
	h1 { color: #e9f1fe; font-size: 24px; line-height: 1.3; letter-spacing: -.65px; font-weight: 600; }
	.environment { font-size: 12px; color: var(--desk-accent); background: #14243a; border-radius: 6px; padding: 4px 8px; }
	.environment.live { color: #efbc77; background: #efbc7714; }
	.environment::before { content: ''; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: currentColor; margin: 0 6px 1px 0; }
	.tools { color: #c1d3ec; font-size: 13px; font-weight: 500; }
	.tools > * { background: #111a28; border: 1px solid #2b3b52; min-height: 36px; padding: 7px 11px; border-radius: 8px; }
	.tools .views { gap: 2px; padding: 3px; background: #0b121d; }
	.views button { padding: 5px 10px; border-radius: 6px; color: var(--muted); }
	.views button[aria-pressed=true] { background: #20314a; color: #e4edfc; }
	.desk-outline:hover, .tools [aria-expanded=true] { background: #20314a; color: white; }
	.views button:hover { color: white; }
	.power { color: var(--loss); padding: 8px; }
	.tools .power:hover { background: #ff94a11c; color: var(--loss); border-color: #633a48; }
	.empty { padding-block: clamp(24px, 3vw, 40px); align-content: center; }
	.empty-symbol { display: grid; place-items: center; width: 46px; aspect-ratio: 1; border-radius: 14px; color: var(--desk-accent); background: #8dbfff12; margin-bottom: 5px; }
	.empty-action { display: inline-flex; align-items: center; gap: 7px; font-weight: 550; color: #07182c; background: #92c5ff; border-radius: 8px; padding: 9px 14px; margin-top: 6px; }
	.empty-action:hover { background: #b4d8ff; }
	.diagnostics {display:contents}
	.diagnostics.open,.control-details:not([hidden]) {display:grid;gap:10px;min-width:0}
	.notice {color:#efbc77;font-size:13px;text-align:left;padding:10px 14px;background:#efbc770a;border:1px solid #efbc7738;border-radius:10px}
	.notice :global(svg) {margin-left:auto}
	.notice span {overflow-wrap:anywhere}
	footer {color:var(--muted);font-size:12px;padding:5px 0 8px}
	footer button {margin-right:auto}
	footer a:hover,footer button:hover {color:var(--desk-accent)}
	.ticket summary {cursor:pointer;list-style:none;background:var(--desk-accent);color:var(--bg-primary);font-weight:600;text-align:center;border-radius:8px;padding:10px;margin-bottom:10px}
	.ticket[open] summary {background:var(--desk-selected);color:var(--desk-accent)}
	.panel-tabs {display:flex;justify-content:space-between;border-bottom:1px solid var(--line)}
	.panel-tabs button {min-height:50px;border-bottom:2px solid transparent;margin-bottom:-1px;font-size:13px;font-weight:600;color:var(--muted)}
	.panel-tabs button[aria-selected=true]{border-color:var(--desk-accent);color:var(--text-primary)}
	.manager {padding:2px var(--pad) var(--pad);gap:16px}
	.desk :global(.rounded-xl:not(.summary)) {border-radius:14px;background-color:#101824;border-color:var(--line)}
	.desk :global([class~="text-[#5ccac4]"]){color:var(--gain)}
	.desk :global([class~="text-[#f2956f]"]){color:var(--loss)}
	.workspace{display:grid;grid-template-columns:minmax(0,1fr) minmax(318px,27%);gap:15px;min-width:0}
	.workspace.single {grid-template-columns:minmax(0,1fr)}
	.lower {align-items:start}
	.book-stack {display:grid;grid-template-columns:minmax(0,1fr);gap:15px;min-width:0}
	.activity {padding:var(--pad)}
	.event {width:100%;display:flex;gap:12px;padding:14px 0;align-items:center;text-align:left;font-size:13px}
	.event b,.event small {display:block}
	.event small {color:var(--muted);font-size:12px}
	.event>small {margin-left:auto}
	.event:hover {color:var(--desk-accent)}
	.event+.event {border-top:1px solid var(--line)}
	.manager-body{max-height:372px;flex:1}
	@container (max-width:650px) {
		h1 {font-size:21px}
		.tools {font-size:12px;gap:6px}
		.tools>* {min-height:34px;padding-inline:8px}
		.views button {justify-content:center;flex:1}
		.tools .views {width:100%}
		.tools .desk-outline:not(.power) {flex:auto;justify-content:center}
		.desk .manager {padding-inline:14px}
	}
	@container desk (max-width:355px) {
		.tools .desk-outline:not(.power):not([aria-label]) :global(svg) { display:none; }
		.tools .views button { padding-inline: 3px; }
	}
	@container (max-width:939px){
		.workspace{grid-template-columns:minmax(0,1fr)}
		.lower:not(.portfolio):not(.single)>div:last-child{order:-1}
		.lower .activity{display:none}
		.focus {gap:0}
		.focus:not(.single) .manager {border-radius:0 0 14px 14px;border-top:0}
		.focus :global([data-testid=desk-chart]){border-radius:14px 14px 0 0}
		.manager-body{max-height:none}
	}
</style>
