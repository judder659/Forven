import { writable } from 'svelte/store';
import {
	getProprStatus, getProprOverview, getProprMirror, getProprPerformance,
	type ProprStatus, type ProprOverview, type ProprMirror, type ProprScorecard
} from '$lib/api/propr';

type Read = 'access' | 'overview' | 'mirror' | 'performance';
type Section<T> = { data: T | null; busy: boolean; error: string; checked: number };
const empty = <T>(): Section<T> => ({ data: null, busy: false, error: '', checked: 0 });
const initial = () => ({
	access: empty<ProprStatus>(),
	overview: empty<ProprOverview>(),
	mirror: empty<ProprMirror>(),
	performance: empty<ProprScorecard>(),
	pending: false,
	generation: 0
});
type Snapshot = ReturnType<typeof initial>;

const messages: Record<Read, string> = {
	access: 'Could not check Propr access. Check the Forven connection and retry.',
	overview: 'Venue data is unavailable. Check the account connection and retry.',
	mirror: 'Could not read the mirror. Retry before changing the roster.',
	performance: 'Could not refresh performance. Check the Propr connection and retry.'
};

function changed(a: ProprStatus, b: ProprStatus): boolean {
	return a.api_key_configured !== b.api_key_configured || a.credential_revision !== b.credential_revision
		|| a.environment_key !== b.environment_key || a.base_url !== b.base_url;
}

/** One reader per mounted page. An old request can never replace a newer account or a post-action read. */
export function createProprReader() {
	let state = initial();
	const { subscribe, set } = writable(state);
	const active = new Map<Read, AbortController>();
	let poll: ReturnType<typeof setInterval> | undefined;
	let checkCard: ReturnType<typeof setTimeout> | undefined;
	let attempts = 0;
	let stopped = false;
	let details = false;
	let projection: boolean | undefined;
	function needsRecords() {
		return details && state.mirror.data?.mode === 'track_record';
	}

	function update(change: Partial<Snapshot>) {
		state = { ...state, ...change };
		set(state);
	}

	function cancel(section: Read) {
		active.get(section)?.abort();
		active.delete(section);
		if (section === 'performance') {
			clearTimeout(checkCard);
			checkCard = undefined;
			attempts = 0;
		}
	}

	function reset() {
		for (const name of ['access', 'overview', 'mirror', 'performance'] as const) cancel(name);
		projection = undefined;
		state = { ...initial(), generation: state.generation + 1 };
		set(state);
	}

	function scheduleCard() {
		if (checkCard || stopped || document.hidden) return;
		checkCard = setTimeout(() => {
			checkCard = undefined;
			if (!document.hidden && state.access.data?.enabled && state.access.data.api_key_configured) {
				void read('performance');
			}
		}, Math.min(2_000 * 2 ** attempts++, 10_000));
	}

	async function read(name: Read, force = false) {
		if (stopped || active.has(name)) return;
		if (name !== 'access' && (state.access.error || !state.access.data?.enabled)) return;
		if ((name === 'performance' || name === 'overview') && !state.access.data?.api_key_configured) return;
		const control = new AbortController();
		active.set(name, control);
		const { signal } = control;
		const current = () => !stopped && active.get(name) === control && !signal.aborted;
		update({ [name]: { ...state[name], busy: true } });
		try {
			if (name === 'access') {
				const local = await getProprStatus(false, signal);
				if (!current()) return;
				if (typeof local?.enabled !== 'boolean') throw new Error();
				if (!local.enabled || (state.access.data && changed(state.access.data, local))) reset();
				update({ access: { data: local, busy: false, error: '', checked: Date.now() } });
				if (!local.enabled) return;
				void read('mirror');
				if (local.api_key_configured) {
					void read('overview');
					// Never restart an older backend's blocking rebuild on every poll.
					if (!local.background_scorecard) {
						update({ performance: { ...empty<ProprScorecard>(), error: 'Restart Forven with the current backend to load performance.' } });
					} else if (!checkCard) void read('performance');
				}
			} else if (name === 'mirror') {
				const mirror = await getProprMirror(signal);
				if (!current()) return;
				if (typeof mirror?.enabled !== 'boolean' || !mirror.strategies || !Array.isArray(mirror.candidates)) throw new Error();
				const modeChanged = state.mirror.data && state.mirror.data.mode !== mirror.mode;
				update({ mirror: { data: mirror, busy: false, error: '', checked: Date.now() } });
				if (state.access.data?.background_scorecard && (modeChanged || (needsRecords() && !projection))) {
					cancel('performance');
					void read('performance');
				}
			} else if (name === 'overview') {
				const overview = await getProprOverview(signal);
				if (!current()) return;
				if (!overview?.status?.enabled) throw new Error();
				const previous = state.overview.data?.status;
				if (overview.status.credential_revision !== undefined &&
					overview.status.credential_revision !== state.access.data?.credential_revision) throw new Error();
				if (previous?.account_id && overview.status.account_id &&
					(previous.account_id !== overview.status.account_id || previous.attempt_id !== overview.status.attempt_id)) {
					reset();
					void read('access');
					return;
				}
				const error = overview.status.account_error ? 'No active account could be verified. Check your challenge and retry.'
					: !overview.status.connected || overview.status.connection_error
						? 'Could not verify the venue connection. Check your Propr key and retry.' : '';
				const data = { ...overview, status: { ...overview.status, credential_revision: state.access.data?.credential_revision } };
				update({ overview: { data, busy: false, error, checked: Date.now() } });
			} else {
				if (!state.access.data?.background_scorecard) throw new Error();
				const include = needsRecords();
				projection = include;
				const card = force ? await getProprPerformance(include, signal, true) : await getProprPerformance(include, signal);
				if (!current()) return;
				if ('pending' in card) {
					update({ pending: true, performance: { ...state.performance, busy: false, error: '' } });
					scheduleCard();
				} else {
					if (!Array.isArray(card.strategies) || !Array.isArray(card.trades)) throw new Error();
					const pending = Boolean(card.refreshing);
					const data = { ...card, track_record: { ...card.track_record, included: include } };
					const old = state.performance.data;
					const newer = old && Date.parse(old.generated_at) > Date.parse(card.generated_at) &&
						old.track_record?.included === include ? old : data;
					update({ pending, performance: { data: newer, busy: false, error: '', checked: Date.now() } });
					if (pending) scheduleCard();
					else {
						clearTimeout(checkCard);
						checkCard = undefined;
						attempts = 0;
					}
				}
			}
		} catch {
			if (!current()) return;
			if (name === 'access') {
				// A transient local outage must lock actions without discarding unsaved drafts.
				for (const section of ['overview', 'mirror', 'performance'] as const) cancel(section);
				update({
					access: { ...state.access, busy: false, error: messages.access },
					mirror: { ...state.mirror, busy: false }, overview: { ...state.overview, busy: false },
					performance: { ...state.performance, busy: false }, pending: false
				});
			} else {
				update({ [name]: { ...state[name], busy: false, error: messages[name] },
					...(name === 'performance' ? { pending: false } : {}) });
			}
		} finally {
			if (active.get(name) === control) active.delete(name);
		}
	}

	function refresh() { return read('access'); }

	function reloadAfterWrite(kind: 'key' | 'mirror' | 'venue') {
		if (stopped) return;
		if (kind === 'key') {
			reset();
			void refresh();
			return;
		}
		for (const name of ['overview', 'mirror', 'performance'] as const) cancel(name);
		update({
			mirror: kind === 'mirror' ? empty<ProprMirror>() : { ...state.mirror, busy: false },
			overview: { ...state.overview, busy: false, checked: 0 },
			performance: empty<ProprScorecard>(),
			pending: false
		});
		void read('mirror');
		void read('overview');
		void read('performance', true);
	}

	function onVisibility() {
		if (document.hidden) {
			clearTimeout(checkCard);
			checkCard = undefined;
		} else void refresh();
	}

	return {
		subscribe, refresh, reloadAfterWrite,
		retry(name: Read) {
			if (name === 'performance') {
				clearTimeout(checkCard);
				checkCard = undefined;
				attempts = 0;
			}
			void read(name, name === 'performance');
		},
		showRecords(value: boolean) {
			if (details === value) return;
			details = value;
			if (needsRecords() && !projection && state.access.data?.background_scorecard) {
				cancel('performance');
				void read('performance');
			}
		},
		start() {
			void refresh();
			poll = setInterval(() => { if (!document.hidden) void refresh(); }, 30_000);
			document.addEventListener('visibilitychange', onVisibility);
			return () => {
				stopped = true;
				clearInterval(poll);
				document.removeEventListener('visibilitychange', onVisibility);
				reset();
			};
		}
	};
}
