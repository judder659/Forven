// What the pipeline explainer says about each active strategy, turned into the
// words and tones the Forge shows. The explainer (GET /lifecycle/pipeline/explain)
// dry-runs the real gates, so these labels describe the same verdict the
// promotion path would reach; nothing here re-derives a gate.

import type { PipelineExplainBlocker, PipelineExplainProbationEvidence, PipelineExplainStrategy } from '$lib/api/lifecycle';

export type Tone = 'ok' | 'info' | 'wait' | 'caution' | 'fail' | 'idle';

export type ForgeStatusKey =
	| 'awaiting_operator'
	| 'entries_held'
	| 'blocked_merit'
	| 'slot_contention'
	| 'ready'
	| 'in_flight'
	| 'waiting_evidence'
	| 'probation'
	| 'live'
	| 'unknown';

export interface StatusMeta {
	key: ForgeStatusKey;
	label: string;
	/** One-word form for tight spots (the pipeline rail). */
	short: string;
	tone: Tone;
	/** Lower sorts first: what needs the operator floats to the top. */
	rank: number;
	help: string;
}

export const STATUS_META: Record<ForgeStatusKey, StatusMeta> = {
	awaiting_operator: {
		key: 'awaiting_operator',
		label: 'Needs your review',
		short: 'review',
		tone: 'caution',
		rank: 0,
		help: 'An approval is waiting on you before this strategy can move.',
	},
	entries_held: {
		key: 'entries_held',
		label: 'New entries held',
		short: 'held',
		tone: 'caution',
		rank: 1,
		help: 'New live entries are blocked. Existing positions can still be managed.',
	},
	blocked_merit: {
		key: 'blocked_merit',
		label: 'Blocked on merit',
		short: 'blocked',
		tone: 'fail',
		rank: 1,
		help: 'It was measured and missed a quality bar. Waiting will not fix it: revise, re-optimize or archive.',
	},
	slot_contention: {
		key: 'slot_contention',
		label: 'Slot taken',
		short: 'slot taken',
		tone: 'caution',
		rank: 2,
		help: 'Another strategy holds the slot it needs; a dethrone decides which one keeps it.',
	},
	ready: {
		key: 'ready',
		label: 'Ready to promote',
		short: 'ready',
		tone: 'ok',
		rank: 3,
		help: 'Every gate for the next stage passes.',
	},
	in_flight: {
		key: 'in_flight',
		label: 'Validating',
		short: 'validating',
		tone: 'info',
		rank: 4,
		help: 'A validation run is in flight; its verdict lands on its own.',
	},
	waiting_evidence: {
		key: 'waiting_evidence',
		label: 'Gathering evidence',
		short: 'gathering',
		tone: 'wait',
		rank: 5,
		help: 'Nothing has failed. The gate needs more evidence (paper days, trades or fresh validation) first.',
	},
	probation: {
		key: 'probation',
		label: 'Probation',
		short: 'probation',
		tone: 'caution',
		rank: 6,
		help: 'Trading live at reduced size until its live trades confirm the backtest.',
	},
	live: {
		key: 'live',
		label: 'Live',
		short: 'trading',
		tone: 'ok',
		rank: 7,
		help: 'Trading real capital at full size.',
	},
	unknown: {
		key: 'unknown',
		label: 'Not assessed',
		short: 'unassessed',
		tone: 'idle',
		rank: 8,
		help: 'The pipeline explainer has not reported on this strategy yet.',
	},
};

/** The workflow requires a manual restart later, but there is no approval to sign. */
export function needsFreshHistory(entry: PipelineExplainStrategy | null | undefined): boolean {
	return !!entry && !entry.pending_approval
		&& (entry.stage === 'quick_screen' || entry.stage === 'gauntlet')
		&& (entry.status === 'awaiting_operator' || entry.status === 'waiting_evidence')
		&& (entry.blockers?.[0]?.code ?? entry.gate_reason_code) === 'prior_research_overlap';
}

/**
 * The words for one strategy, specific to where it is. Paper strategies are
 * waiting on the probation entry checks, so they read as the check that holds
 * them ("Confirming 1/3", "Paper losing"); probation strategies show their size
 * and live-trade count. Every other stage uses the plain status words.
 */
export function entryStatusMeta(
	entry: PipelineExplainStrategy | null | undefined,
	fallbackStatus: string | null | undefined = null,
): StatusMeta {
	const base = statusMeta(entry?.status ?? fallbackStatus);
	if (!entry) return base;
	if (entry.stage === 'gauntlet' && entry.status === 'waiting_evidence'
		&& (entry.blockers?.[0]?.code ?? entry.gate_reason_code) === 'peer_coverage') {
		return {
			...base, label: 'Peer comparison blocked', short: 'peer hold', tone: 'caution',
			help: 'The paper gate needs comparable returns for every active peer. Eligible historical reports are rebuilt automatically. Check peer settings and overlapping dates if coverage stays incomplete.',
		};
	}
	if (needsFreshHistory(entry)) {
		return {
			...STATUS_META.waiting_evidence,
			label: 'Waiting for fresh data',
			short: 'waiting',
			help: 'Earlier research used part of the confirmation period. Restart the full screen in Gauntlet once the entire confirmation window uses new bars.',
		};
	}
	const probation = entry.evidence?.probation;
	if (entry.stage === 'paper' && probation?.failing?.includes('held_back') && probation.codes?.held_back === 'holdout_review') {
		return {
			...base,
			label: 'Review held-back evidence',
			short: 'review needed',
			tone: 'caution',
			help: 'The recorded held-back result cannot be verified. An operator must review its origin and parameters before probation. Keep this sample sealed.',
		};
	}
	if (base.key === 'awaiting_operator') return base;
	if (entry.stage === 'live_graduated' && entry.evidence?.live_entry_block) {
		return STATUS_META.entries_held;
	}
	if (entry.pipeline_stage === 'probation' || base.key === 'probation') {
		const size = probation?.size_pct;
		const sizeText = typeof size === 'number' ? ` ${Math.round(size)}%` : '';
		if (probation?.shared_pool_active) {
			const { completed_cycles, required_cycles } = probation;
			const progress = typeof completed_cycles === 'number' && typeof required_cycles === 'number'
				? ` · ${completed_cycles}/${required_cycles} settled` : '';
			return {
				...STATUS_META.probation, label: `First-live check${sizeText}${progress}`,
				help: 'The shared pool verifies completed trade cycles before allowing normal size.',
			};
		}
		const trades = probation?.live_trades;
		const need = probation?.graduate_trades;
		const tradesText = typeof trades === 'number' && typeof need === 'number' ? ` · ${trades}/${need} live trades` : '';
		const paused = probation?.state === 'paused' ? ' · paused' : probation?.state === 'demoting' ? ' · demoting' : '';
		return { ...STATUS_META.probation, label: `Probation${sizeText}${tradesText}${paused}` };
	}
	if (entry.stage !== 'paper' || !probation) return base;
	const failing = new Set(probation.failing ?? []);
	if (base.key === 'ready') {
		if (failing.size || probation.eligible === false) {
			return { ...STATUS_META.waiting_evidence, label: probation.shared_pool_active ? 'Refresh live checks' : 'Refresh probation checks', help: 'Open the strategy and refresh its eligibility checks.' };
		}
		if (probation.shared_pool_active) {
			return { ...base, label: 'Ready for first live check', short: 'ready', help: 'Review the proposed live size and risks on the strategy page.' };
		}
		return { ...base, label: 'Ready for probation', short: 'ready', help: 'Every probation check passes. Review the live size on the strategy page before confirming.' };
	}
	if (failing.has('deflated_sharpe')) {
		const score = probation.deflated_sharpe;
		const rejected = probation.codes?.deflated_sharpe === 'sharpe_reject';
		const measured = typeof score?.current === 'number' && typeof score.required === 'number';
		const reason = score?.unavailable_reason;
		const help = rejected
			? `${measured ? `Deflated Sharpe is ${score.current} and must reach ${score.required}. ` : ''}Review selection bias and the confirmed paper results before revising this strategy.`
			: reason === 'insufficient_forward_returns'
				? 'Wait for more matching paper trades with varying returns.'
				: reason === 'insufficient_backtest_returns' || reason === 'confirmation_unavailable'
					? 'Restore or rerun the confirmation backtest to measure Deflated Sharpe.'
					: 'Check the confirmation backtest and matching paper trades, then refresh the probation checks.';
		return {
			...base, label: rejected ? 'Deflated Sharpe below target' : 'Deflated Sharpe pending',
			tone: rejected ? 'fail' : 'wait', short: 'confidence', help,
		};
	}
	const thin = failing.has('edge_covers_costs');
	const held = paperHoldMeta(base, failing, probation);
	if (held && thin) {
		// Name the other outstanding check as well as the thin edge.
		return {
			...held,
			label: `${held.label} · thin edge`,
			help: `${held.help} The strategy must also meet the configured cost coverage requirement before probation.`,
		};
	}
	if (held) return held;
	const edgePaper = probation.edge_paper;
	if (thin && edgePaper && edgePaper.retire_at > 0) {
		return {
			...base,
			label: edgePaper.need ? `Edge thin · proving on paper ${edgePaper.trades}/${edgePaper.need}` : 'Edge thin · proving on paper',
			short: 'edge thin',
			tone: 'wait',
			help: `Paper trades must show that the edge covers costs. ${edgePaper.need ? `Forven checks after ${edgePaper.need} matching trades. ` : ''}If it remains below the configured threshold after ${edgePaper.retire_at} trades, Forven archives the strategy.`,
		};
	}
	if (thin && base.key === 'blocked_merit') {
		return {
			...base,
			label: 'Edge too thin',
			short: 'edge thin',
			tone: 'fail',
			help: 'The measured edge falls short of the configured cost coverage requirement. Review the cost assumptions and paper results before revising this strategy.',
		};
	}
	return base;
}

/** The probation check that holds a paper strategy, leaving out the thin-edge check. */
function paperHoldMeta(
	base: StatusMeta,
	failing: Set<string>,
	probation: PipelineExplainProbationEvidence,
): StatusMeta | null {
	const pick = (label: string, short: string, tone: Tone, help: string): StatusMeta => ({ ...base, label, short, tone, help });
	const codes = probation.codes ?? {};
	// Older servers did not send per-check codes. A verdict on a different
	// check cannot establish that the held-back sample failed.
	const soleLegacyFailure = !codes.held_back && failing.size === 1 && base.key === 'blocked_merit';
	if (failing.has('held_back') && (codes.held_back === 'holdout_reject' || soleLegacyFailure)) {
		return pick('Failed held-back data', 'held back', 'fail', 'It lost on the data kept back from research.');
	}
	if (codes.backtest_trades === 'backtest_rebuild_failed' || codes.backtest_trades === 'backtest_too_few_trades') {
		return pick(
			codes.backtest_trades === 'backtest_too_few_trades' ? 'Backtest too few trades' : 'Backtest trades missing',
			'no backtest',
			'fail',
			'Probation limits come from its backtest trades, and they are not there. Re-run its backtest on the strategy page, or archive it. It keeps paper trading meanwhile.',
		);
	}
	if (failing.has('robustness')) {
		if (codes.robustness === 'robustness_missing') {
			return pick(
				'Robustness missing',
				'robustness',
				'wait',
				'Required robustness tests have not finished for its current parameters yet.',
			);
		}
		return pick(
			'Failed robustness',
			'robustness',
			'fail',
			'One or more required robustness tests failed. Review the results in the strategy’s Gauntlet report before revising it. The strategy stays on paper.',
		);
	}
	if (failing.has('paper_breakeven')) {
		return pick('Paper losing', 'losing', 'caution', 'Still paper trading. Probation needs paper at breakeven or better.');
	}
	if (failing.has('paper_confirmation')) {
		const days = probation.slow && probation.need_days ? `, ${Math.floor(Number(probation.paper_days ?? 0))}/${probation.need_days}d` : '';
		return pick(
			`Confirming ${probation.matched}/${probation.need_trades}${days}`,
			'confirming',
			'wait',
			'Paper trades so far that matched what the backtest would have done. Probation needs this many.',
		);
	}
	if (failing.has('coin_volume')) {
		const current = probation.coin_volume?.current;
		const floor = probation.coin_volume?.required;
		const coin = probation.home_coin || 'The home market';
		if (codes.coin_volume === 'low_market_volume') {
			const observed = typeof current === 'number' && typeof floor === 'number'
				? `${coin} traded $${current.toLocaleString('en-US')} in 24h. The live minimum is $${floor.toLocaleString('en-US')}. `
				: '';
			return pick('Market volume below floor', 'low volume', 'caution',
				`${observed}Keep paper trading until volume recovers.`);
		}
		return pick('Market volume pending', 'volume', 'wait',
			`24h volume for ${probation.home_coin || 'the home market'} is unavailable. Check public market data and refresh probation checks.`);
	}
	if (failing.has('held_back') && codes.held_back === 'holdout_budget_exhausted') {
		return pick(
			'Held-back test queued',
			'queued',
			'wait',
			'Its strategy type has used this quarter’s held-back tests. It waits for the next quarter, when the best paper records go first. Nothing to do.',
		);
	}
	if (codes.backtest_trades === 'backtest_rebuilding') {
		return pick('Rebuilding backtest', 'rebuilding', 'wait', 'Its backtest trades file was missing, so Forven is re-running the backtest by itself.');
	}
	if (failing.has('cooldown')) {
		return pick('Cooling down', 'cooling', 'wait', 'It was demoted from probation recently and waits out the cooldown first.');
	}
	if (failing.has('capacity') || failing.has('live_admission')) {
		return pick('No room live', 'no room', 'caution', 'Probation is full, or the live account has no room for it right now.');
	}
	return null;
}

export function statusMeta(status: string | null | undefined): StatusMeta {
	const key = String(status ?? '').trim().toLowerCase();
	if (key === 'queued') {
		return { ...STATUS_META.in_flight, label: 'Validation queued', short: 'queued', help: 'The scheduler will start the next validation step automatically.' };
	}
	if (key === 'collecting') {
		return { ...STATUS_META.in_flight, label: 'Collecting result', short: 'collecting', help: 'The worker finished. The scheduler will collect the result.' };
	}
	return STATUS_META[key as ForgeStatusKey] ?? STATUS_META.unknown;
}

/** Text + dot classes per tone, in the strategy page's palette. */
export const TONE_TEXT: Record<Tone, string> = {
	ok: 'text-[#3cc48f]',
	info: 'text-[#7fb2ff]',
	wait: 'text-sc-ink2',
	caution: 'text-[#e7b24a]',
	fail: 'text-[#f2956f]',
	idle: 'text-sc-ink3',
};

export const TONE_DOT: Record<Tone, string> = {
	ok: 'bg-[#3cc48f]',
	info: 'bg-[#7fb2ff]',
	wait: 'border border-sc-ink2 bg-transparent',
	caution: 'bg-[#e7b24a]',
	fail: 'bg-[#e5574f]',
	idle: 'bg-sc-ink4',
};

export const TONE_BAR: Record<Tone, string> = {
	ok: 'bg-[#3cc48f]',
	info: 'bg-[#7fb2ff]',
	wait: 'bg-sc-ink3',
	caution: 'bg-[#e7b24a]',
	fail: 'bg-[#e5574f]',
	idle: 'bg-sc-line2',
};

export const TONE_PILL: Record<Tone, string> = {
	ok: 'border-[#3cc48f]/40 bg-[#3cc48f]/10 text-[#3cc48f]',
	info: 'border-[#7fb2ff]/40 bg-[#7fb2ff]/10 text-[#7fb2ff]',
	wait: 'border-sc-line2 bg-sc-panel2 text-sc-ink2',
	caution: 'border-[#e7b24a]/40 bg-[#e7b24a]/10 text-[#e7b24a]',
	fail: 'border-[#e5574f]/45 bg-[#e5574f]/10 text-[#f2956f]',
	idle: 'border-sc-line2 text-sc-ink3',
};

const REASON_PREFIXES = [
	/^live gate:\s*/i,
	/^paper gate:\s*/i,
	/^quick screen reject:\s*/i,
	/^quick-screen reject:\s*/i,
	/^gauntlet gate:\s*/i,
	/^gauntlet failed_gate:\s*/i,
];

/** The first clause of a gate reason, without the gate prefix. */
export function cleanReason(text: string | null | undefined, { firstClause = true } = {}): string {
	let out = String(text ?? '').trim();
	if (!out) return '';
	for (const prefix of REASON_PREFIXES) out = out.replace(prefix, '');
	// Live-path refusals read "BLOCKED BTC live — <why>"; the why is the useful part.
	out = out.replace(/^BLOCKED\s+\S+\s+live\s*(?:—|--|-)\s*/i, '');
	out = out.replace(/IS->OOS/g, 'IS→OOS').replace(/\s+/g, ' ');
	if (firstClause) {
		const cut = out.search(/ — | -- |\. (?=[A-Z])/);
		if (cut > 12) out = out.slice(0, cut);
	}
	out = out.replace(/[.;:,\s]+$/, '');
	return out.charAt(0).toUpperCase() + out.slice(1);
}

/** "strategy_dethrone_recommendation" → "dethrone recommendation". */
export function approvalTypeLabel(type: string | null | undefined): string {
	return String(type ?? '')
		.replace(/^strategy_/, '')
		.replace(/_/g, ' ')
		.trim() || 'approval';
}

export interface StatusLine {
	/** One line for a table cell. */
	text: string;
	/** The full wording, for a tooltip or the drawer. */
	full: string;
}

/** The one sentence that says why a strategy is where it is. */
export function statusLine(entry: PipelineExplainStrategy | null | undefined): StatusLine {
	if (!entry) return { text: '', full: '' };
	const approval = entry.pending_approval;
	if (entry.status === 'awaiting_operator' && approval) {
		const text = `Approval #${approval.id} · ${approvalTypeLabel(approval.approval_type)}`;
		return { text, full: approval.reason ? `${text} — ${approval.reason}` : text };
	}
	const reason = entry.gate_reason || entry.blockers?.[0]?.reason || '';
	if (needsFreshHistory(entry)) {
		// Older holds carry the close only in their message. Keep intraday
		// precision and never present this boundary as a scheduled retry.
		const close = /^Earlier research used bars through (\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):00(?:\+00:00|Z)\./.exec(reason);
		const text = close
			? `Confirmation must start on or after ${close[1]} ${close[2]} UTC`
			: 'Restart the full screen once confirmation uses only new bars';
		return { text, full: reason || text };
	}
	const hold = entry.evidence?.live_entry_block;
	if (entry.stage === 'live_graduated' && hold) {
		const text = hold === 'Shared capital approval held (account_unverified)'
			? 'Shared capital account unverified' : cleanReason(hold);
		return { text, full: reason || hold };
	}
	const replay = entry.evidence?.paper_revalidation;
	if (entry.stage === 'paper' && replay?.strategy_id === entry.id && entry.status !== 'awaiting_operator') {
		const text = {
			queued: 'Paper recheck queued · Runs automatically',
			running: 'Paper recheck running · Testing saved settings',
			retry: replay.reason_code === 'open_position'
				? 'Paper recheck waits for the position to close'
				: 'Paper recheck will retry automatically',
			held: `Paper recheck on hold · ${replay.message}`,
			passed: 'Paper recheck passed · Probation checks are separate',
		}[replay.status];
		return { text, full: [text, replay.action, reason].filter(Boolean).join(' — ') };
	}
	if (reason) return { text: cleanReason(reason), full: cleanReason(reason, { firstClause: false }) };
	const next = entry.next_action?.label || entry.next_transition?.trigger || '';
	return { text: cleanReason(next), full: next };
}

export interface ProgressItem {
	key: string;
	label: string;
	current: number;
	threshold: number;
	unit: string;
	met: boolean;
	/** 0–1 toward the threshold (capped). */
	fraction: number;
}

function progressItem(key: string, label: string, current: number, threshold: number, unit: string): ProgressItem {
	const met = current >= threshold;
	return { key, label, current, threshold, unit, met, fraction: threshold > 0 ? Math.max(0, Math.min(1, current / threshold)) : 1 };
}

/** Paper progress toward probation: matched paper trades (and days, for slow strategies). */
export function paperProgress(entry: PipelineExplainStrategy | null | undefined): ProgressItem[] {
	if (!entry || entry.stage !== 'paper') return [];
	const p = entry.evidence?.probation;
	if (!p || !Number.isFinite(Number(p.need_trades)) || Number(p.need_trades) <= 0) return [];
	const out = [progressItem('paper_confirmation', 'Matched trades', Number(p.matched ?? 0), Number(p.need_trades), 'trades')];
	if (p.slow && Number(p.need_days) > 0) {
		out.push(progressItem('paper_days', 'Days', Math.floor(Number(p.paper_days ?? 0)), Number(p.need_days), 'days'));
	}
	return out;
}

export const BLOCKER_KIND_LABEL: Record<string, string> = {
	evidence: 'Evidence',
	merit: 'Merit',
	contention: 'Slot',
	advisory: 'Advisory',
};

export function blockerTone(blocker: PipelineExplainBlocker): Tone {
	switch (blocker.kind) {
		case 'merit':
			return 'fail';
		case 'contention':
			return 'caution';
		case 'advisory':
			return 'idle';
		default:
			return 'wait';
	}
}

/** Live and paper stage labels the Forge uses everywhere. */
export const STAGE_LABEL: Record<string, string> = {
	quick_screen: 'Quick screen',
	gauntlet: 'Gauntlet',
	paper: 'Paper',
	probation: 'Probation',
	live_graduated: 'Live',
	archived: 'Archived',
	rejected: 'Rejected',
	backtest_failed: 'Backtest failed',
	// The retired Parked lane; old archival sentences still name it.
	research_only: 'Parked',
};

export function stageLabel(stage: string | null | undefined): string {
	const key = String(stage ?? '').trim().toLowerCase();
	return STAGE_LABEL[key] ?? (key ? key.replace(/_/g, ' ') : '—');
}
