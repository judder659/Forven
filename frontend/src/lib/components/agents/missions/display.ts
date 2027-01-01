import { ApiError, asRecord } from '$lib/api/core';
import type { TaskContainer } from '$lib/api/lifecycle';
import type { MissionCommand, MissionLimits, MissionSource, MissionState, ResearchMission, SettingsReport } from '$lib/api/researchMissions';
import { TONE_PILL, type Tone } from '$lib/utils/forge/status';
import { parseUtc } from '$lib/utils/forge/time';

const tones: Record<MissionState, Tone> = {
	draft: 'idle', proposed: 'wait', active: 'info', paused: 'wait', blocked: 'caution',
	awaiting_decision: 'caution', completed: 'ok', failed: 'fail', cancelled: 'idle', expired: 'idle',
};

export const stateStyle = (state: MissionState) => TONE_PILL[tones[state] ?? 'idle'];
export const missionHref = (id?: string) => '/agents?tab=missions' + (id ? '&missionId=' + encodeURIComponent(id) : '');
export function discoveriesHref(missionId?: string | null, finding?: string): string {
	const query = new URLSearchParams({ tab: 'discoveries' });
	if (missionId) query.set('missionId', missionId);
	if (finding) query.set('finding', finding);
	return '/agents?' + query;
}
export function missionOwned(row: TaskContainer): boolean {
	return !!row.mission_id || row.type === 'research_comparison' || row.type === 'review_experiment' || row.agent_id === '@skeptic';
}
export function runStatusLabel(status: string): string {
	if (status === 'paused_manual' || status === 'mission_paused') return 'paused';
	if (status === 'mission_running') return 'running';
	if (status === 'mission_pending') return 'queued';
	return status;
}
export const label = (name: string) => name.replace(/_/g, ' ').replace(/^./, c => c.toUpperCase());
export const sourceLabel = (source: MissionSource) => source === 'synthetic' ? 'Synthetic demo' : source === 'local' ? 'Local data' : 'Unknown data';
export const subjectLabel = (mission: ResearchMission) =>
	mission.subject === 'portfolio' ? 'Paper portfolio' : mission.subject === 'setting' ? 'Settings replay' : sourceLabel(mission.source);

/** Each verified FIFO pair replays the same jobs in order. Compare the time
 * from the start of the replay, since the admission clock can move. */
export function matchedStarts({ worker_policy: policy, previews }: SettingsReport) {
	if (policy?.mode !== 'headless' || policy.order !== 'fifo' || policy.execution_slots !== 1 ||
		!previews || previews.length !== 4 || new Set(previews.map(p => p.preview_id)).size !== 4) return null;
	const counts = { earlier: 0, same: 0, later: 0 };
	for (const { baseline, variant } of previews) {
		const a = baseline.claim_minutes;
		const b = variant.claim_minutes;
		if (!a?.length || !b || a.length !== b.length || a.length !== baseline.claims || b.length !== variant.claims ||
			a.length !== baseline.attempts || b.length !== variant.attempts) return null;
		for (let i = 0; i < a.length; i++) {
			if (![a, b].every(times => Number.isSafeInteger(times[i]) && times[i] >= 0 &&
				(i === 0 || times[i] > times[i - 1]))) return null;
			counts[b[i] < a[i] ? 'earlier' : b[i] === a[i] ? 'same' : 'later']++;
		}
	}
	return counts;
}

export function measure(value: number | null | undefined, unit = '') {
	return value == null || !Number.isFinite(value) ? 'Unavailable'
		: value.toLocaleString('en-US', { maximumFractionDigits: 6 }) + unit;
}
export const providerSummary = (tokens: number) => {
	const split = tokens === 16 ? ' (12 input, 4 output)' : '';
	return `A free local test provider uses ${count(tokens)} simulated tokens${split} per declaration and costs $0. Paid providers are unavailable.`;
};

export function timestamp(value: string | null): string {
	const ms = parseUtc(value);
	return ms === null ? 'Unavailable' : new Date(ms).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
}

const dollars = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 });
export const money = (value: number | null) =>
	value !== null && Number.isSafeInteger(value) ? dollars.format(value / 1_000_000) : 'Unconfirmed';
export const count = (n: number | null) => n !== null && Number.isSafeInteger(n) ? n.toLocaleString('en-US') : 'Unconfirmed';

export function signed(value: number | null, unit: '%' | ' pp'): string {
	return value === null || !Number.isFinite(value)
		? 'Unavailable'
		: value.toLocaleString('en-US', { maximumFractionDigits: 6, signDisplay: 'exceptZero' }) + unit;
}

/** Never round a submitted cap up or turn a blank into an explicit zero. */
export function readLimits(experiments: number, tokens: number, usd: string, deadline: string): MissionLimits {
	if (!Number.isInteger(experiments) || experiments < 1 || experiments > 100) {
		throw new Error('Choose between 1 and 100 experiments.');
	}
	if (!Number.isInteger(tokens) || tokens < 0 || tokens > 100_000_000) {
		throw new Error('Choose a whole number of tokens from 0 to 100,000,000.');
	}
	const [whole, fraction = ''] = usd.trim().split('.');
	const micros = Number(whole) * 1_000_000 + Number(fraction.padEnd(6, '0'));
	if (!/^(?:\d+|\d*\.\d{1,6})$/.test(usd.trim()) || micros > 1_000_000_000) {
		throw new Error('Enter $0 to $1,000 with up to six decimal places.');
	}
	const end = parseUtc(deadline);
	const now = Date.now();
	if (!end || end <= now || end > now + 30 * 86_400_000) {
		throw new Error('Choose a UTC deadline within the next 30 days.');
	}
	return {
		max_experiments: experiments,
		max_tokens: tokens,
		max_cost_microusd: micros,
		deadline: new Date(end).toISOString(),
	};
}

export const accessDenied = (error: unknown) => error instanceof ApiError && [401, 403].includes(error.status);
export const changedMessage = 'This mission changed. Review the latest version and choose your action again.';

/** A declined receipt check may be a conflict on the same version. */
export function conflictMessage(error: ApiError, id: string, body: MissionCommand): string {
	const detail = asRecord(asRecord(error.payload)?.detail);
	const current = asRecord(detail?.current);
	if (current?.id !== id || current.version !== body.expected_version) return changedMessage;
	if (body.action === 'reconcile') return 'Reconciliation was declined. Check for a matching held usage receipt. The allowance remains unchanged.';
	if (body.action === 'handoff') return 'Validation acceptance is unconfirmed. Review the registered candidate and its current gate report before deciding again.';
	return 'The action was declined. Review the current mission and any pending work.';
}

export function readError(error: unknown): string {
	if (accessDenied(error)) return 'Operator access is required to read missions.';
	if (error instanceof ApiError && error.status === 404) return 'This mission or route is unavailable on this profile.';
	return 'Could not refresh research records. Check your connection.';
}

export function requestKey(): string {
	return crypto.randomUUID?.() ??
		Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}
