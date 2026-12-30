import { getJournal, type DeskMode, type JournalEvent } from '$lib/api/desk';
import { fmtDateTime, parseTs } from './format';

export const JOURNAL_DAYS = 30;

export interface JournalRead {
	events: JournalEvent[];
	at: number | null;
	state: 'loading' | 'complete' | 'partial' | 'unavailable' | 'stale';
}

export function emptyJournal(): JournalRead {
	return { events: [], at: null, state: 'loading' };
}

/** Keep the last results only within the same strategy and mode. */
export async function readJournal(mode: DeskMode, strategyId: string | null, previous: JournalRead): Promise<JournalRead> {
	try {
		const result = await getJournal(mode, { strategyId: strategyId ?? undefined, days: JOURNAL_DAYS, limit: 600 });
		const at = parseTs(result.generated_at);
		if (result.mode !== mode || result.strategy_id !== strategyId || !at || !Array.isArray(result.events)
			|| (strategyId && result.events.some(event => event.strategy_id !== strategyId))) {
			throw new Error('Unverified journal scope');
		}
		const complete = result.truncated === false && result.window_days === JOURNAL_DAYS;
		return { events: result.events, at, state: complete ? 'complete' : 'partial' };
	} catch {
		return { ...previous, state: previous.at === null ? 'unavailable' : 'stale' };
	}
}

export function journalNotice(read: JournalRead, now: number): string {
	// The desk polls every minute. An overdue read cannot establish a clean window.
	if (read.state === 'loading') return 'Checking journal…';
	if (read.at === null) return 'Journal unavailable.';
	const stamp = fmtDateTime(read.at);
	if (read.state === 'stale' || now - read.at > 120_000 || read.at > now + 60_000) {
		return `Journal out of date. Last report ${stamp}.`;
	}
	return read.state === 'partial' ? `Partial journal. Only part of the last ${JOURNAL_DAYS} days is available as of ${stamp}.` : '';
}
