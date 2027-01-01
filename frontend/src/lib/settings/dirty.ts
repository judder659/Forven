import { writable, get } from 'svelte/store';
import { SETTINGS_MANIFEST } from './manifest';

export const dirtyFields = writable<Set<string>>(new Set());
export const originalValues = writable<Record<string, unknown>>({});
// pendingValues holds the latest in-flight edits keyed by entry id.
// Sections derive their display `currentValues` from originals + pending.
export const pendingValues = writable<Record<string, unknown>>({});
export const savingSettings = writable(false);
export const walletSettingsWrites = writable(0);
// Only flags leave the local panel. Provider credentials stay inside its draft.
export const researchGuard = writable({ dirty: false, saving: false });
export const PROFILE_GUARD = Symbol('operator profile navigation guard');
export type ProfileGuard = { dirty: boolean; saving: boolean };

// An older preset may still include an obsolete switch for a mandatory rule.
const requirements = new Set(SETTINGS_MANIFEST.filter((entry) => entry.type === 'requirement').map((entry) => entry.id));

function equal(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (a === null || b === null) return a === b;
  if (typeof a !== typeof b) return false;
  if (typeof a === 'object') return JSON.stringify(a) === JSON.stringify(b);
  return false;
}

export function markField(id: string, value: unknown): void {
  if (requirements.has(id)) return;
  const original = get(originalValues)[id];
  if (equal(value, original) && !get(savingSettings)) {
    revertField(id);
    return;
  }
  dirtyFields.update((set) => {
    const next = new Set(set);
    if (equal(value, original)) next.delete(id);
    else next.add(id);
    return next;
  });
  pendingValues.update((p) => ({ ...p, [id]: value }));
}

/** Rebase drafts on a fresh read. Keep edits back to the old value while a
 * write is in flight so the write can acknowledge only the values it sent. */
export function rebaseOriginals(fresh: Record<string, unknown>): void {
  const saving = get(savingSettings);
  const pending = Object.fromEntries(Object.entries(get(pendingValues))
    .filter(([id, value]) => saving || !equal(value, fresh[id])));
  originalValues.set(fresh);
  pendingValues.set(pending);
  dirtyFields.set(new Set(Object.keys(pending).filter((id) => !equal(pending[id], fresh[id]))));
}

export function revertField(id: string): void {
  dirtyFields.update((set) => {
    const next = new Set(set);
    next.delete(id);
    return next;
  });
  pendingValues.update((p) => {
    if (!(id in p)) return p;
    const next = { ...p };
    delete next[id];
    return next;
  });
}

export function clearDirty(): void {
  dirtyFields.set(new Set());
  pendingValues.set({});
}

/** Acknowledge only the exact values in a completed section write. */
export function acceptSavedSection(section: string, submitted: Record<string, unknown>): void {
  const originals = { ...get(originalValues) };
  const pending = { ...get(pendingValues) };
  const dirty = new Set(get(dirtyFields));
  for (const entry of SETTINGS_MANIFEST) {
    const id = entry.id;
    if (entry.backendSection !== section || !(id in submitted)) continue;
    // The credential is write-only. Even the in-memory baseline must be empty.
    originals[id] = entry.type === 'secret' ? '' : submitted[id];
    if (id in pending && !equal(pending[id], submitted[id])) {
      // An edit back to the previous original became dirty during the request.
      if (equal(pending[id], originals[id])) dirty.delete(id);
      else dirty.add(id);
    } else {
      delete pending[id];
      dirty.delete(id);
    }
  }
  originalValues.set(originals);
  pendingValues.set(pending);
  dirtyFields.set(dirty);
}

function setByDotPath(target: Record<string, unknown>, path: string, value: unknown): void {
  const parts = path.split('.');
  let cursor: Record<string, unknown> = target;
  for (let i = 0; i < parts.length - 1; i++) {
    const key = parts[i];
    const next = cursor[key];
    if (!next || typeof next !== 'object') {
      cursor[key] = {};
    }
    cursor = cursor[key] as Record<string, unknown>;
  }
  cursor[parts[parts.length - 1]] = value;
}

// Number-type fields mark `null` while the operator clears/retypes them (the
// input transiently reads ''). Persisting that null poisons backend configs
// (e.g. a null gauntlet.min_trades crashes every promotion-gate evaluation),
// so the save bar refuses to submit while any dirty numeric field is empty.
export function listEmptyNumericDirtyFields(
  currentValues: Record<string, unknown>,
): Array<{ id: string; label: string }> {
  const dirty = get(dirtyFields);
  const manifestById = new Map(SETTINGS_MANIFEST.map((e) => [e.id, e]));
  const empty: Array<{ id: string; label: string }> = [];
  for (const id of dirty) {
    const entry = manifestById.get(id);
    if (!entry || entry.type !== 'number') continue;
    const value = currentValues[id];
    if (typeof value !== 'number' || !Number.isFinite(value)) {
      empty.push({ id, label: entry.label });
    }
  }
  return empty;
}

// These inputs display whole percentages. Send canonical fractions even for
// 0.25% and 1%, which the legacy API would otherwise treat as 25% and 100%.
const displayedRatioPaths = new Set([
  'quick_screen.max_drawdown_pct',
  'gauntlet.max_drawdown_pct',
  'gauntlet.mc_max_dd_p95',
  'paper_trading.max_drawdown_pct',
  'live_graduated.decay_kill_switch_pct',
  'paper_pool.retire_max_drawdown_pct',
  'robustness_thresholds.wfa_fold_pass_rate_min',
  'robustness_thresholds.param_jitter_pass_rate_min',
]);

export function groupDirtyByBackendSection(
  currentValues: Record<string, unknown>,
): Record<string, Record<string, unknown>> {
  const grouped: Record<string, Record<string, unknown>> = {};
  const dirty = get(dirtyFields);
  const manifestById = new Map(SETTINGS_MANIFEST.map((e) => [e.id, e]));
  for (const id of dirty) {
    const entry = manifestById.get(id);
    if (!entry || entry.type === 'requirement') continue;
    const section = entry.backendSection;
    if (!grouped[section]) grouped[section] = {};
    const value = currentValues[id];
    const stored =
      section === 'pipeline' && displayedRatioPaths.has(entry.backendPath) && typeof value === 'number'
        ? value / 100
        : value;
    setByDotPath(grouped[section], entry.backendPath, stored);
  }
  return grouped;
}
