/**
 * Global open/prefill/layout state for the single in-app assistant panel.
 *
 * One panel is mounted in the layout; any page can open it (or open it with a
 * prefilled / auto-sent prompt) through these helpers — replacing the old
 * pattern where pages mounted their own AIChatPanel instance.
 */
import { writable } from 'svelte/store';

export const DEFAULT_ASSISTANT_WIDTH = 440;
export const WIDE_ASSISTANT_WIDTH = 640;
export const MIN_ASSISTANT_WIDTH = 360;
export const MAX_ASSISTANT_WIDTH = 760;

const WIDTH_STORAGE_KEY = 'forven_assistant_width';

function loadInitialWidth(): number {
	if (typeof window === 'undefined') return DEFAULT_ASSISTANT_WIDTH;
	try {
		const raw = Number(window.localStorage.getItem(WIDTH_STORAGE_KEY));
		if (Number.isFinite(raw) && raw >= MIN_ASSISTANT_WIDTH && raw <= MAX_ASSISTANT_WIDTH) {
			return Math.round(raw);
		}
	} catch {
		// ignore storage errors
	}
	return DEFAULT_ASSISTANT_WIDTH;
}

function saveWidth(width: number): void {
	if (typeof window === 'undefined') return;
	try {
		window.localStorage.setItem(WIDTH_STORAGE_KEY, String(width));
	} catch {
		// ignore storage errors
	}
}

export function clampAssistantWidth(width: number): number {
	return Math.max(MIN_ASSISTANT_WIDTH, Math.min(MAX_ASSISTANT_WIDTH, Math.round(width)));
}

export interface AssistantUIState {
	open: boolean;
	prefill: string;
	prefillKey: number; // bump to populate the composer without auto-sending
	sendKey: number; // bump to request an auto-send of the current prefill
	width: number;
}

export const assistantUI = writable<AssistantUIState>({
	open: false,
	prefill: '',
	prefillKey: 0,
	sendKey: 0,
	width: loadInitialWidth(),
});

/** Open the panel. Optionally prefill the input, and optionally auto-send it. */
export function openAssistant(prefill?: string, autoSend = false): void {
	const hasPrefill = typeof prefill === 'string' && prefill.length > 0;
	assistantUI.update((s) => ({
		...s,
		open: true,
		prefill: prefill ?? '',
		prefillKey: hasPrefill && !autoSend ? s.prefillKey + 1 : s.prefillKey,
		sendKey: autoSend ? s.sendKey + 1 : s.sendKey,
	}));
}

export function closeAssistant(): void {
	assistantUI.update((s) => ({ ...s, open: false }));
}

export function toggleAssistant(): void {
	assistantUI.update((s) => ({ ...s, open: !s.open }));
}

export function setAssistantWidth(width: number): void {
	const clamped = clampAssistantWidth(width);
	saveWidth(clamped);
	assistantUI.update((s) => ({ ...s, width: clamped }));
}

export function toggleAssistantWide(): void {
	assistantUI.update((s) => {
		const next = s.width >= WIDE_ASSISTANT_WIDTH - 20 ? DEFAULT_ASSISTANT_WIDTH : WIDE_ASSISTANT_WIDTH;
		saveWidth(next);
		return { ...s, width: next };
	});
}
