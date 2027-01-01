import type { ProfileDraft, TradeMode } from './manualBacktest';

export const RUNS_KEY = 'forven.manualBacktest.runs.v1';
export const VIEWED_KEY = 'forven.manualBacktest.viewed.v1';
export const DRAFT_KEY = 'forven.manualBacktest.draft.v1';
export const EXAMPLE_KEY = 'forven.manualBacktest.example.v1';
export const LAST_DRAFT_KEY = 'forven.manualBacktest.lastDraft.v1';
export const MAX_RUNS = 12;

export interface RunRecord {
	resultId: string;
	jobId: string;
	strategyKey: string;
	label: string;
	market: string;
	requestedStart: string;
	requestedEnd: string;
	overrides: string[];
	submittedAt: number;
	finishedAt?: number;
	status: 'queued' | 'running' | 'succeeded' | 'failed' | 'detached';
	progress?: string;
	error?: string;
	summary?: { returnPct: number | null; sharpe: number | null; maxDrawdownPct: number | null; trades: number | null };
}

function object(value: unknown): value is Record<string, unknown> {
	return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function id(value: unknown): value is string {
	return typeof value === 'string' && !!value.trim() && value !== '.' && value !== '..'
		&& !/[\\/?#]/.test(value);
}

function numberOrNull(value: unknown): boolean {
	return value === null || Number.isFinite(value);
}

function validRun(value: unknown): value is RunRecord {
	if (!object(value) || !id(value.jobId) || !id(value.resultId)) return false;
	if (typeof value.status !== 'string' || !['queued', 'running', 'succeeded', 'failed', 'detached'].includes(value.status)) return false;
	if (![value.label, value.market, value.strategyKey, value.requestedStart, value.requestedEnd]
		.every((item) => typeof item === 'string')) return false;
	if (!Array.isArray(value.overrides) || !value.overrides.every((item) => typeof item === 'string')) return false;
	if (!Number.isFinite(value.submittedAt) || (value.finishedAt != null && !Number.isFinite(value.finishedAt))) return false;
	if (value.error != null && typeof value.error !== 'string') return false;
	if (value.progress != null && typeof value.progress !== 'string') return false;
	const summary = value.summary;
	return summary == null || (object(summary) &&
		[summary.returnPct, summary.sharpe, summary.maxDrawdownPct, summary.trades].every(numberOrNull));
}

/** Browser storage can contain incomplete rows from an interrupted or older build. */
export function sessionRuns(raw: unknown): RunRecord[] {
	if (!Array.isArray(raw)) return [];
	const runs: RunRecord[] = [];
	for (const row of raw) {
		if (validRun(row) && !runs.some((r) => r.resultId === row.resultId || r.jobId === row.jobId)) {
			runs.push(row);
			if (runs.length === MAX_RUNS) break;
		}
	}
	return runs;
}

let pendingRun: Promise<RunRecord> | null = null;

export function pendingManualRun(): Promise<RunRecord> | null {
	return pendingRun;
}

/** An accepted run belongs to the browser session, even if its form unmounts. */
export function trackManualSubmission(submit: () => Promise<RunRecord>): Promise<RunRecord> {
	if (pendingRun) return pendingRun;
	const work = submit().then(record => {
		let stored: RunRecord[] = [];
		try { stored = sessionRuns(JSON.parse(sessionStorage.getItem(RUNS_KEY) ?? '[]')); }
		catch { /* Recover from older or broken storage. */ }
		try {
			sessionStorage.setItem(RUNS_KEY, JSON.stringify(sessionRuns([record, ...stored])));
		} catch { /* The mounted page can still follow a receipt without storage. */ }
		return record;
	});
	pendingRun = work;
	const settled = () => { if (pendingRun === work) pendingRun = null; };
	void work.then(settled, settled);
	return work;
}

interface Draft {
	selectedKey: string;
	source: 'mine' | 'builtin';
	symbol: string;
	timeframe: string;
	startDate: string;
	endDate: string;
	paramsDraft: Record<string, unknown>;
	profileDraft: ProfileDraft;
	initialCapital: number | null;
	feeBps: number | null;
	slippageBps: number | null;
	leverage: number | null;
	tradeMode: TradeMode | '';
	overrideProfile: boolean;
	showExecution: boolean;
}

export function validDraft(draft: unknown): draft is Draft {
	if (!object(draft) || !object(draft.paramsDraft) || !object(draft.profileDraft)) return false;
	const profile = draft.profileDraft;
	return !!draft.selectedKey && [draft.selectedKey, draft.symbol, draft.timeframe, draft.startDate, draft.endDate]
		.every((value) => typeof value === 'string')
		&& (draft.source === 'builtin' || draft.source === 'mine')
		&& typeof draft.overrideProfile === 'boolean' && typeof draft.showExecution === 'boolean'
		&& typeof draft.tradeMode === 'string' && ['', 'long_only', 'short_only', 'both'].includes(draft.tradeMode)
		&& typeof profile.sizingMode === 'string' && ['full', 'fraction', 'fixed', 'atr'].includes(profile.sizingMode)
		&& [draft.initialCapital, draft.feeBps, draft.slippageBps, draft.leverage, profile.riskPct,
			profile.fixedSize, profile.atrMultiplier, profile.stopLossPct, profile.takeProfitPct,
			profile.trailingStopPct, profile.timeStopBars].every(numberOrNull);
}

export function resumeBacktestHref(): string | null {
	try {
		const last = sessionStorage.getItem(LAST_DRAFT_KEY);
		if (last?.startsWith(DRAFT_KEY + ':')) {
			const strategy = last.slice(DRAFT_KEY.length + 1);
			if (id(strategy) && hasStoredDraft(last)) {
				return '/backtest/new?strategy=' + encodeURIComponent(strategy) + '&resume=1';
			}
		}
		const example = hasStoredDraft(EXAMPLE_KEY);
		if (last === EXAMPLE_KEY && example) return '/backtest/new?example=1&resume=1';
		if (hasStoredDraft(DRAFT_KEY)) return '/backtest/new?resume=1';
		if (example) return '/backtest/new?example=1&resume=1';
		const runs = sessionRuns(JSON.parse(sessionStorage.getItem(RUNS_KEY) ?? '[]'));
		if (runs.length || pendingManualRun()) return '/backtest/new?resume=1';
	} catch { /* Storage is optional. */ }
	return null;
}

function hasStoredDraft(key: string): boolean {
	try {
		return validDraft(JSON.parse(sessionStorage.getItem(key) ?? 'null'));
	} catch {
		return false;
	}
}
