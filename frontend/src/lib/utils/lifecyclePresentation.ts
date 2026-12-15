import type { LifecycleEvent } from '$lib/api';

export interface LifecycleStageDescriptor {
	key: string;
	label: string;
	kind: 'past' | 'current' | 'future' | 'terminal';
	tooltip?: string;
}

const STAGE_ALIASES: Record<string, string> = {
	researching: 'quick_screen',
	developing: 'quick_screen',
	ideation: 'quick_screen',
	candidate: 'quick_screen',
	generated: 'quick_screen',
	// A retired request for review is not evidence of deployment.
	review: 'quick_screen',
	ceo_review: 'quick_screen',
	ceoreview: 'quick_screen',
	'ceo-review': 'quick_screen',
	research_only: 'research_only',
	'research-only': 'research_only',
	researchonly: 'research_only',
	backtesting: 'gauntlet',
	testing: 'gauntlet',
	validation: 'gauntlet',
	ranked: 'gauntlet',
	paper_trading: 'paper',
	papertrading: 'paper',
	'paper-trading': 'paper',
	paper_queued: 'paper',
	paper_running: 'paper',
	paper_evaluated: 'paper',
	paper_staging: 'paper',
	deployed: 'live_graduated',
	live: 'live_graduated',
	execution: 'live_graduated',
	promoted: 'live_graduated',
	graveyard: 'archived',
	retired: 'archived',
	trash: 'archived',
	killed: 'archived',
	deprecated: 'archived',
	failed: 'rejected',
	'backtest-failed': 'backtest_failed',
	backtestfailed: 'backtest_failed',
};

const STAGE_LABELS: Record<string, string> = {
	quick_screen: 'Quick Screen',
	research_only: 'Research Only',
	gauntlet: 'Gauntlet',
	paper: 'Paper',
	live_graduated: 'Live',
	rejected: 'Rejected',
	backtest_failed: 'Backtest failed',
	archived: 'Archived',
};

export function normalizeLifecycleStage(value: string | null | undefined): string {
	const normalized = String(value ?? '').trim().toLowerCase();
	if (!normalized) return '';
	return Object.hasOwn(STAGE_ALIASES, normalized) ? STAGE_ALIASES[normalized] : normalized;
}

const ACTIVE_STAGES = ['quick_screen', 'gauntlet', 'paper', 'live_graduated'];
const INACTIVE_STAGES = ['rejected', 'archived', 'backtest_failed'];

/** Valid persisted stages. Keep the historical label for events only. */
export function persistedStage(value: string | null | undefined): string | null {
	const stage = normalizeLifecycleStage(value);
	if (stage === 'research_only') return 'archived';
	return ACTIVE_STAGES.includes(stage) || INACTIVE_STAGES.includes(stage) ? stage : null;
}

/** Read aliases are intentionally broader than the targets of a write. */
export function manualStageTarget(value: string): string {
	const stage = String(value ?? '').trim().toLowerCase();
	if (normalizeLifecycleStage(stage) === 'live_graduated' || stage === 'probation') {
		throw new Error('Review probation checks on the strategy page before enabling live trading.');
	}
	if (!['researching', 'quick_screen', 'backtesting', 'gauntlet', 'paper_trading', 'paper',
		'graveyard', 'archived', 'retired', 'rejected'].includes(stage)) {
		throw new Error('Unknown or retired stage. Refresh the strategy and choose a current stage.');
	}
	return normalizeLifecycleStage(stage);
}

/** Forward moves go through each gate. Live entry uses the probation controls. */
export function canMoveStage(from: string, to: string): boolean {
	const current = persistedStage(from);
	if (!current || current === to || to === 'live_graduated') return false;
	if (INACTIVE_STAGES.includes(current)) return to === 'quick_screen';
	if (to === 'rejected' || to === 'archived') return true;
	const index = ACTIVE_STAGES.indexOf(to);
	return index >= 0 && index <= ACTIVE_STAGES.indexOf(current) + 1;
}

export function lifecycleStageLabel(value: string | null | undefined): string {
	const normalized = normalizeLifecycleStage(value);
	if (!normalized) return '--';
	return STAGE_LABELS[normalized] ?? normalized.replace(/[_-]+/g, ' ').replace(/\b\w/g, (match) => match.toUpperCase());
}

export function buildLifecycleStageDescriptors(
	currentState: string | null | undefined,
	stages: ReadonlyArray<{ key: string; label: string; tooltip?: string }>,
): LifecycleStageDescriptor[] {
	const normalizedCurrent = normalizeLifecycleStage(currentState);
	const currentIndex = stages.findIndex((stage) => stage.key === normalizedCurrent);

	return stages.map((stage, index) => ({
		key: stage.key,
		label: stage.label,
		tooltip: stage.tooltip,
		kind:
			normalizedCurrent === 'rejected' || normalizedCurrent === 'archived'
				? 'future'
				: currentIndex === index
					? 'current'
					: currentIndex > index
						? 'past'
						: 'future',
	}));
}

export function summarizeLifecycleEvent(event: LifecycleEvent): string {
	const fromLabel = lifecycleStageLabel(event.from_state);
	const toLabel = lifecycleStageLabel(event.to_state);
	if (event.reason && event.reason.trim()) {
		return `${fromLabel} -> ${toLabel}: ${event.reason.trim()}`;
	}
	return `${fromLabel} -> ${toLabel}`;
}

export function lifecycleActorLabel(actor: string | null | undefined): string {
	const normalized = String(actor ?? '').trim();
	if (!normalized) return 'system';
	return normalized.replace(/[_-]+/g, ' ');
}

export function sortLifecycleEventsDescending(events: LifecycleEvent[]): LifecycleEvent[] {
	return [...events].sort((left, right) => {
		const leftTs = Date.parse(left.created_at || '');
		const rightTs = Date.parse(right.created_at || '');
		return rightTs - leftTs;
	});
}
