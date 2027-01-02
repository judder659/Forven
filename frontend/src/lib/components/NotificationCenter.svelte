<script lang="ts">
	import { goto } from '$app/navigation';
	import { onDestroy, tick } from 'svelte';
	import { dismissable } from '$lib/actions/dismissable';
	import {
		addToast,
		clearSnooze,
		dismissAll,
		dismissToast,
		dismissingNotificationIds,
		getSnoozeOptions,
		hydrateBackendNotifications,
		snoozeNotifications,
		snoozeUntil,
		toasts,
		type ToastItem,
	} from '$lib/stores/toasts';
	import { getCategory } from '$lib/notifications/catalog';
	import { notificationPrefs, popupEnabled, setNotificationPrefs } from '$lib/stores/notificationPrefs';

	const SETTINGS_HREF = '/settings#notifications';
	const LOG_HREF = '/diagnostics';

	let open = false;
	let showSnoozeMenu = false;
	let pendingMute: ToastItem | null = null;
	let undoMute: ToastItem | null = null;
	let savingMute = false;
	let dismissalError = '';
	let muteButton: HTMLButtonElement;
	let cancelMute: HTMLButtonElement;
	let undoButton: HTMLButtonElement;
	let trigger: HTMLButtonElement;
	const snoozeOptions = getSnoozeOptions();

	let now = Date.now();
	const nowTimer = typeof window === 'undefined' ? null : setInterval(() => (now = Date.now()), 15_000);
	onDestroy(() => {
		if (nowTimer !== null) clearInterval(nowTimer);
	});

	$: snoozeActive = $snoozeUntil > now;
	$: count = $toasts.length;
	$: if (pendingMute && !$toasts.some(item => item.id === pendingMute?.id)) pendingMute = null;
	$: badgeLabel = count > 99 ? '99+' : String(count);
	$: hasError = $toasts.some((t) => t.critical || t.type === 'error');
	$: hasWarning = !hasError && $toasts.some((t) => t.type === 'warning');
	$: badgeTone = hasError
		? 'bg-red-500 text-sc-ink'
		: hasWarning
			? 'bg-yellow-400 text-black'
			: 'bg-sc-ink text-black';

	function togglePanel() {
		open = !open;
		if (!open) closePanel();
		else {
			now = Date.now();
			void hydrateBackendNotifications();
		}
	}

	function closePanel() {
		open = false;
		pendingMute = null;
		showSnoozeMenu = false;
	}

	function openItem(t: ToastItem) {
		closePanel();
		if (t.href) void goto(t.href);
	}

	async function dismiss(t: ToastItem) {
		dismissalError = '';
		try {
			await dismissToast(t.id);
		} catch (err) {
			dismissalError = err instanceof Error ? err.message : 'Could not acknowledge this notification.';
		}
	}

	async function handleDismissAll() {
		dismissalError = '';
		try {
			await dismissAll();
		} catch (err) {
			dismissalError = err instanceof Error ? err.message : 'Could not acknowledge the notifications.';
		}
	}

	function muteKey(t: ToastItem): string | null {
		const popup = getCategory(t.category)?.popup;
		return popup && !popup.locked && popup.key ? popup.key : null;
	}

	async function reviewMute(t: ToastItem, opener: HTMLButtonElement) {
		pendingMute = t;
		muteButton = opener;
		await tick();
		cancelMute?.focus();
	}

	async function changeMute(t: ToastItem, enabled: boolean) {
		const key = muteKey(t);
		if (!key || savingMute) return;
		savingMute = true;
		try {
			await setNotificationPrefs({ [key]: enabled });
			if (popupEnabled($notificationPrefs, t.category!) !== enabled) throw new Error('Preference was not applied.');
			pendingMute = null;
			undoMute = enabled ? null : t;
		} catch (err) {
			addToast(err instanceof Error ? err.message : 'Could not change notification preferences.', 'error');
		} finally {
			savingMute = false;
			await tick();
			if (open) (pendingMute ? cancelMute : undoMute ? undoButton : trigger)?.focus();
		}
	}

	function handleSnooze(durationMs: number) {
		snoozeNotifications(durationMs);
		showSnoozeMenu = false;
		now = Date.now();
	}

	function openLink(href: string) {
		closePanel();
		void goto(href);
	}

	function formatPnl(pnl: number): string {
		const pct = pnl * 100;
		return `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
	}

	function formatSnoozeRemaining(ms: number): string {
		const minutes = Math.max(1, Math.ceil(ms / 60000));
		if (minutes < 60) return `${minutes}m`;
		const hours = Math.floor(minutes / 60);
		const mins = minutes % 60;
		if (mins === 0) return `${hours}h`;
		return `${hours}h ${mins}m`;
	}

	function formatRelativeTime(ts: number, currentNow: number): string {
		const diffSec = Math.max(0, Math.floor((currentNow - ts) / 1000));
		if (diffSec < 45) return 'just now';
		const diffMin = Math.floor(diffSec / 60);
		if (diffMin < 60) return `${diffMin}m ago`;
		const diffHr = Math.floor(diffMin / 60);
		if (diffHr < 24) return `${diffHr}h ago`;
		const diffDay = Math.floor(diffHr / 24);
		return `${diffDay}d ago`;
	}

	function formatFullTime(ts: number): string {
		const dt = new Date(ts);
		return Number.isNaN(dt.getTime()) ? '' : dt.toLocaleString();
	}

	function accentBorder(type: ToastItem['type']): string {
		switch (type) {
			case 'success': return 'border-l-emerald-500';
			case 'error': return 'border-l-red-500';
			case 'warning': return 'border-l-yellow-400';
			default: return 'border-l-transparent';
		}
	}
</script>

{#snippet body(t: ToastItem)}
	<div class="flex items-center gap-1.5 min-w-0">
		<span class="text-xs font-medium text-sc-ink break-words leading-snug">{t.message}</span>
		{#if t.repeat > 1}
			<span class="shrink-0 text-[10px] text-sc-ink3 tabular-nums" title="{t.repeat} times">×{t.repeat}</span>
		{/if}
	</div>
	{#if t.detail || typeof t.pnlPct === 'number'}
		<div class="mt-0.5 flex items-center gap-2 min-w-0 text-[11px]">
			{#if typeof t.pnlPct === 'number'}
				<span class="shrink-0 font-mono tabular-nums {t.pnlPct >= 0 ? 'text-emerald-400' : 'text-red-400'}">{formatPnl(t.pnlPct)}</span>
			{/if}
			{#if t.detail}
				<span class="text-sc-ink2 line-clamp-2 break-words">{t.detail}</span>
			{/if}
		</div>
	{/if}
	<div class="mt-1 text-[10px] text-sc-ink3 tabular-nums" title={formatFullTime(t.createdAt)}>
		{formatRelativeTime(t.createdAt, now)}
	</div>
{/snippet}

<div class="inline-flex items-center sm:relative" use:dismissable={closePanel}>
	<button
		type="button"
		bind:this={trigger}
		data-testid="notification-center-trigger"
		class="rounded-md relative inline-flex h-7 w-7 items-center justify-center border transition-colors {open
			? 'border-sc-ink bg-sc-panel2 text-sc-ink'
			: snoozeActive
				? 'border-yellow-900 bg-yellow-500/5 text-yellow-400 hover:bg-sc-panel2'
				: 'border-sc-line2 bg-sc-panel2/60 text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink'}"
		aria-label={count > 0 ? `Notifications (${count})` : 'Notifications'}
		aria-expanded={open}
		aria-haspopup="dialog"
		title={snoozeActive
			? `Notifications paused (${formatSnoozeRemaining($snoozeUntil - now)} left)`
			: count > 0
				? `${count} notification${count === 1 ? '' : 's'}`
				: 'Notifications'}
		on:click={togglePanel}
	>
		<svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true">
			{#if snoozeActive}
				<path stroke-linecap="round" stroke-linejoin="round" d="M13.73 21a2 2 0 01-3.46 0M18.63 13A17.888 17.888 0 0118 8a6 6 0 00-9.33-5M6.26 6.26A5.86 5.86 0 006 8c0 7-3 9-3 9h14M1 1l22 22" />
			{:else}
				<path stroke-linecap="round" stroke-linejoin="round" d="M15 17h5l-1.405-1.405A2.032 2.032 0 0118 14.158V11a6.002 6.002 0 00-4-5.659V5a2 2 0 10-4 0v.341C7.67 6.165 6 8.388 6 11v3.159c0 .538-.214 1.055-.595 1.436L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9" />
			{/if}
		</svg>
		{#if count > 0}
			<span
				data-testid="notification-badge"
				class="absolute -top-1.5 -right-1.5 min-w-[1.1rem] h-[1.1rem] px-1 rounded-full text-[10px] font-bold leading-none flex items-center justify-center tabular-nums {badgeTone}"
			>
				{badgeLabel}
			</span>
		{/if}
	</button>

	{#if open}
		<div
			data-testid="notification-center-panel"
			role="dialog"
			aria-label="Notifications"
			class="font-sans normal-case tracking-normal font-normal absolute right-3 sm:right-0 top-full mt-2 z-[9999] w-[380px] max-w-[calc(100vw-2rem)] max-h-[70vh] rounded-md border border-sc-line2 bg-sc-panel shadow-xl flex flex-col overflow-hidden"
		>
			<div class="px-3 py-2.5 border-b border-sc-line flex items-center justify-between gap-2 shrink-0">
				<div class="flex items-center gap-2 min-w-0">
					<span class="text-xs font-semibold text-sc-ink">Notifications</span>
					{#if count > 0}
						<span class="text-[10px] font-mono tabular-nums px-1.5 py-0.5 rounded bg-sc-panel2 border border-sc-line2 text-sc-ink2">
							{count}
						</span>
					{/if}
				</div>

				<div class="flex items-center gap-1.5 shrink-0">
					{#if snoozeActive}
						<button
							type="button"
							class="rounded text-[11px] px-2 py-1 border border-yellow-900 text-yellow-400 hover:bg-yellow-500/10 transition-colors"
							on:click={clearSnooze}
						>
							Resume
						</button>
					{:else}
						<div class="relative">
							<button
								type="button"
								class="rounded text-[11px] px-2 py-1 border border-sc-line2 text-sc-ink2 hover:bg-sc-panel2 hover:text-sc-ink transition-colors"
								title="Pause incoming event notifications"
								on:click|stopPropagation={() => (showSnoozeMenu = !showSnoozeMenu)}
							>
								Pause
							</button>
							{#if showSnoozeMenu}
								<div
									class="rounded-md absolute right-0 top-full mt-1 z-10 bg-sc-panel border border-sc-line2 py-1 min-w-[140px] shadow-lg"
								>
									{#each snoozeOptions as option}
										<button
											type="button"
											class="w-full text-left px-3 py-1.5 text-[12px] text-sc-ink2 hover:bg-sc-panel2 hover:text-sc-ink transition-colors"
											on:click|stopPropagation={() => handleSnooze(option.ms)}
										>
											For {option.label}
										</button>
									{/each}
								</div>
							{/if}
						</div>
					{/if}

					{#if count > 0}
						<button
							type="button"
							data-testid="dismiss-all-notifications"
							class="rounded text-[11px] px-2 py-1 border border-sc-line2 text-sc-ink2 hover:bg-sc-panel2 hover:text-sc-ink transition-colors disabled:opacity-50"
							disabled={$dismissingNotificationIds.size > 0}
							on:click={handleDismissAll}
						>
							Dismiss all
						</button>
					{/if}
				</div>
			</div>

			{#if dismissalError}
				<p class="m-0 border-b border-sc-line px-3 py-2 text-xs text-red-300" role="alert">{dismissalError}</p>
			{/if}

			{#if snoozeActive}
				<div
					data-testid="snooze-strip"
					class="px-3 py-1.5 border-b border-yellow-900/60 bg-yellow-500/5 flex items-center justify-between gap-2 text-[11px] text-yellow-400 shrink-0"
				>
					<span>Paused for {formatSnoozeRemaining($snoozeUntil - now)} · safety alerts still arrive</span>
				</div>
			{/if}

			{#if pendingMute}
				<div class="flex flex-wrap items-center gap-2 border-b border-sc-line bg-sc-panel2 p-3 text-xs">
					<span class="w-full">Mute “{getCategory(pendingMute.category)?.label}” pop-ups?</span>
					<button class="terminal-button" bind:this={cancelMute} disabled={savingMute}
						on:click={() => { pendingMute = null; muteButton?.focus(); }}>Cancel</button>
					<button class="terminal-button-primary" disabled={savingMute}
						on:click={() => pendingMute && changeMute(pendingMute, false)}>Mute category</button>
				</div>
			{:else if undoMute}
				<div role="status" class="flex flex-wrap items-center justify-between gap-2 border-b border-sc-line p-3 text-xs">
					{getCategory(undoMute.category)?.label} pop-ups muted
					<button class="terminal-button" bind:this={undoButton} disabled={savingMute}
						on:click={() => undoMute && changeMute(undoMute, true)}>Undo</button>
				</div>
			{/if}
			<div
				data-testid="notification-list"
				class="flex-1 min-h-0 overflow-y-auto divide-y divide-sc-line"
			>
				{#if count === 0}
					<div class="px-4 py-10 text-center text-xs text-sc-ink3">
						No notifications.
					</div>
				{:else}
					{#each $toasts as t (t.id)}
						<div
							data-testid="notification-item"
							data-category={t.category ?? ''}
							class="border-l-2 {accentBorder(t.type)} pl-3 pr-2 py-2.5 flex items-start gap-2.5 group transition-colors {t.href ? 'hover:bg-sc-panel2' : ''}"
						>
							<div class="flex-shrink-0 mt-0.5">
								{#if t.type === 'success'}
									<svg class="w-4 h-4 text-emerald-400" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
										<path fill-rule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clip-rule="evenodd" />
									</svg>
								{:else if t.type === 'error'}
									<svg class="w-4 h-4 text-red-500" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
										<path fill-rule="evenodd" d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z" clip-rule="evenodd" />
									</svg>
								{:else if t.type === 'warning'}
									<svg class="w-4 h-4 text-yellow-400" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
										<path fill-rule="evenodd" d="M8.257 3.099c.765-1.36 2.722-1.36 3.486 0l5.58 9.92c.75 1.334-.213 2.98-1.742 2.98H4.42c-1.53 0-2.493-1.646-1.743-2.98l5.58-9.92zM11 13a1 1 0 11-2 0 1 1 0 012 0zm-1-8a1 1 0 00-1 1v3a1 1 0 002 0V6a1 1 0 00-1-1z" clip-rule="evenodd" />
									</svg>
								{:else}
									<svg class="w-4 h-4 text-sc-ink2" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
										<path fill-rule="evenodd" d="M18 10a8 8 0 11-16 0 8 8 0 0116 0zm-7-4a1 1 0 11-2 0 1 1 0 012 0zM9 9a1 1 0 000 2v3a1 1 0 001 1h1a1 1 0 100-2v-3a1 1 0 00-1-1H9z" clip-rule="evenodd" />
									</svg>
								{/if}
							</div>

							{#if t.href}
								<button
									type="button"
									class="flex-1 min-w-0 text-left cursor-pointer"
									title="Open"
									on:click={() => openItem(t)}
								>
									{@render body(t)}
								</button>
							{:else}
								<div class="flex-1 min-w-0">
									{@render body(t)}
								</div>
							{/if}

							<div class="flex-shrink-0 flex items-center gap-0.5">
								{#if muteKey(t) && t.category && popupEnabled($notificationPrefs, t.category)}
									<button
										type="button"
										class="min-h-8 rounded px-2 text-[11px] text-sc-ink2 hover:bg-sc-raise hover:text-sc-ink"
										disabled={savingMute}
										title={`Mute ${getCategory(t.category)?.label} pop-ups…`}
										on:click|stopPropagation={(event) => void reviewMute(t, event.currentTarget)}
									>
										Mute
									</button>
								{/if}
								<button
									type="button"
									aria-label="Dismiss notification"
									class="text-sc-ink3 hover:text-sc-ink transition-colors p-1 disabled:opacity-50"
									disabled={t.backendId !== undefined && $dismissingNotificationIds.has(t.backendId)}
									title="Dismiss"
									on:click|stopPropagation={() => dismiss(t)}
								>
									<svg class="w-3 h-3" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
										<path fill-rule="evenodd" d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z" clip-rule="evenodd" />
									</svg>
								</button>
							</div>
						</div>
					{/each}
				{/if}
			</div>

			<div class="px-3 py-2 border-t border-sc-line bg-sc-panel flex items-center justify-between text-[11px] shrink-0">
				<button
					type="button"
					class="text-sc-ink3 hover:text-sc-ink transition-colors"
					on:click={() => openLink(LOG_HREF)}
				>
					Full log →
				</button>
				<button
					type="button"
					class="text-sc-ink3 hover:text-sc-ink transition-colors"
					on:click={() => openLink(SETTINGS_HREF)}
				>
					Notification settings
				</button>
			</div>
		</div>
	{/if}
</div>
