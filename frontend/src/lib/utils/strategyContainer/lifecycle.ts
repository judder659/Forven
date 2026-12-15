// The lifecycle rail (quick screen → gauntlet → paper → probation → live) and the
// forward-evidence ETA for paper.

import type { LifecycleEvent } from '$lib/api';
import { normalizeLifecycleStage } from '$lib/utils/lifecyclePresentation';
import { fmtDateUtc, fmtNum, isNum, parseTimestamp } from './format';

export const RAIL_STAGES = [
	{ key: 'quick_screen', label: 'Quick screen' },
	{ key: 'gauntlet', label: 'Gauntlet' },
	{ key: 'paper', label: 'Paper' },
	{ key: 'probation', label: 'Probation' },
	{ key: 'live_graduated', label: 'Live' },
] as const;

export type RailStageKey = (typeof RAIL_STAGES)[number]['key'];

export interface RailStage {
	key: RailStageKey;
	label: string;
	/** `stopped`: the stage an archived or rejected strategy left the pipeline from. */
	state: 'done' | 'now' | 'next' | 'stopped';
	meta: string;
	/** 0-1 progress through the stage's time requirement, when one applies. */
	progress: number | null;
}

/** A live strategy's probation standing (live at reduced size). */
export interface ProbationProgress {
	sizePct: number;
	liveTrades: number | null;
	graduateTrades: number | null;
}

export interface PaperProgress {
	days: number | null;
	needDays: number | null;
	trades: number | null;
	needTrades: number | null;
}

/** When the strategy last entered each stage, from its lifecycle events. */
export function stageEntries(events: LifecycleEvent[]): Partial<Record<string, number>> {
	const entries: Partial<Record<string, number>> = {};
	for (const event of events) {
		const to = normalizeLifecycleStage(event.to_state);
		const from = normalizeLifecycleStage(event.from_state);
		const at = parseTimestamp(event.created_at);
		if (!to || to === from || at === null) continue;
		if (entries[to] === undefined || at > (entries[to] as number)) entries[to] = at;
	}
	return entries;
}

export function buildRail(input: {
	stage: string;
	events: LifecycleEvent[];
	gauntletPassed: number | null;
	gauntletTotal: number | null;
	/** Tests whose verdict predates the current parameters. */
	gauntletStale?: number | null;
	heldBackPassed: boolean | null;
	paper: PaperProgress | null;
	liveDays: number | null;
	/** Set while a live strategy trades on probation; it then sits on the Probation step. */
	probation?: ProbationProgress | null;
	/** Unavailable or restricted live authorization takes precedence over a size claim. */
	liveNotice?: string | null;
}): RailStage[] {
	const stored = normalizeLifecycleStage(input.stage);
	const stage = stored === 'live_graduated' && input.probation ? 'probation' : stored;
	const entries = stageEntries(input.events);
	const order = RAIL_STAGES.map((item) => item.key as string);
	const terminal = stage === 'archived' || stage === 'rejected';
	// A terminal strategy stopped in the stage it left for the archive (its latest move
	// into the terminal state); every stage before that one was passed. Without such an
	// event, the furthest stage it entered stands in.
	const exit = terminal
		? ([...input.events]
				.filter((event) => normalizeLifecycleStage(event.to_state) === stage)
				.sort((a, b) => (parseTimestamp(b.created_at) ?? 0) - (parseTimestamp(a.created_at) ?? 0))[0] ?? null)
		: null;
	const stoppedAt = exit ? order.indexOf(normalizeLifecycleStage(exit.from_state)) : -1;
	const reached = terminal
		? stoppedAt >= 0
			? stoppedAt
			: order.reduce((best, key, index) => (entries[key] !== undefined ? index : best), 0)
		: order.indexOf(stage);
	return RAIL_STAGES.map((item, index) => {
		const state: RailStage['state'] = index < reached ? 'done' : index === reached ? (terminal ? 'stopped' : 'now') : 'next';
		const nextEntered = entries[order[index + 1]];
		let meta = '';
		let progress: number | null = null;
		if (item.key === 'quick_screen') {
			meta = state === 'done' ? `Passed ${fmtDateUtc(nextEntered ?? null)}` : state === 'now' ? 'Entry gate on its own backtest' : 'Entry gate';
		} else if (item.key === 'gauntlet') {
			const tests = isNum(input.gauntletPassed) && isNum(input.gauntletTotal)
				? `${input.gauntletPassed}/${input.gauntletTotal} tests${isNum(input.gauntletStale) && input.gauntletStale > 0 ? ` · ${input.gauntletStale} stale` : ''}`
				: null;
			const held = input.heldBackPassed === true ? 'held-back pass' : input.heldBackPassed === false ? 'held-back fail' : null;
			const when = state === 'done' && nextEntered !== undefined ? fmtDateUtc(nextEntered) : null;
			meta = [tests, held, when].filter(Boolean).join(' · ') || 'Robustness suite';
		} else if (item.key === 'paper') {
			const paper = input.paper;
			if (state === 'now' && paper) {
				const days = isNum(paper.days) ? Math.floor(paper.days) : null;
				const trades = !isNum(paper.trades) ? 'Trade count pending' : isNum(paper.needTrades) ? `${paper.trades} of ${paper.needTrades} matched trades` : `${paper.trades} matched trades`;
				const dayText = days !== null && isNum(paper.needDays) && paper.needDays > 0 ? `day ${days} of ${paper.needDays}` : null;
				meta = [trades, dayText].filter(Boolean).join(' · ');
				progress = isNum(paper.trades) && isNum(paper.needTrades) && paper.needTrades > 0 ? Math.min(1, paper.trades / paper.needTrades) : null;
			} else {
				meta = state === 'done' ? `Left paper ${fmtDateUtc(nextEntered ?? entries.live_graduated ?? null)}` : 'Forward test with no money';
			}
		} else if (item.key === 'probation') {
			const p = input.probation;
			if (state === 'now' && p) {
				meta = input.liveNotice || `${Math.round(p.sizePct)}% size · ${p.liveTrades ?? '—'} of ${p.graduateTrades ?? '—'} live trades`;
				progress = isNum(p.liveTrades) && isNum(p.graduateTrades) && p.graduateTrades > 0
					? Math.min(1, p.liveTrades / p.graduateTrades) : null;
			} else {
				meta = state === 'done' ? 'Done' : 'Live at reduced size';
			}
		} else {
			meta = state === 'now' ? input.liveNotice || `${isNum(input.liveDays) ? `Day ${Math.floor(input.liveDays)}` : 'Live'} · full size` : 'Full size';
		}
		if (state === 'stopped') {
			meta = `${stage === 'rejected' ? 'Rejected' : 'Archived'} here${exit ? ` · ${fmtDateUtc(exit.created_at)}` : ''}`;
			progress = null;
		}
		return { key: item.key, label: item.label, state, meta, progress };
	});
}

export interface GateEta {
	remainingTrades: number;
	/** Earliest date the trade count can be met, at the fastest backtest rate. */
	earliest: number;
	/** At the slowest backtest rate. */
	latest: number;
	/** The day the minimum paper duration is met. */
	daysMet: number | null;
	rates: [number, number];
}

const MONTH_MS = 30.4375 * 86_400_000;

/** "May 1, 2027 – Jun 18, 2027", or one date when both ends fall on the same day. */
export function fmtEtaWindow(eta: GateEta): string {
	const a = fmtDateUtc(eta.earliest);
	const b = fmtDateUtc(eta.latest);
	return a === b ? a : `${a} – ${b}`;
}

/** "5.8–7.1", or one rate when only one is known. */
export function fmtEtaRates(eta: GateEta): string {
	const a = fmtNum(eta.rates[0], 1);
	const b = fmtNum(eta.rates[1], 1);
	return a === b ? a : `${a}–${b}`;
}

/**
 * When the paper → live gate can pass on forward evidence, if trades arrive at the
 * backtest's rates (trades a month). Null when the rates or requirements are unknown.
 */
export function paperGateEta(input: {
	now: number;
	stageStart: string | null;
	needDays: number | null;
	needTrades: number | null;
	closedTrades: number;
	rates: Array<number | null>;
}): GateEta | null {
	const rates = input.rates.filter((rate): rate is number => isNum(rate) && rate > 0);
	if (!isNum(input.needTrades) || rates.length === 0) return null;
	const remaining = Math.max(0, input.needTrades - input.closedTrades);
	const fast = Math.max(...rates);
	const slow = Math.min(...rates);
	const start = parseTimestamp(input.stageStart);
	const daysMet = start !== null && isNum(input.needDays) ? start + input.needDays * 86_400_000 : null;
	const floor = daysMet ?? input.now;
	return {
		remainingTrades: remaining,
		earliest: Math.max(floor, input.now + (remaining / fast) * MONTH_MS),
		latest: Math.max(floor, input.now + (remaining / slow) * MONTH_MS),
		daysMet,
		rates: [slow, fast],
	};
}
