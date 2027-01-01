<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import NotificationDetails from './NotificationDetails.svelte';
	import {
		acknowledgeNotification,
		acknowledgeNotifications,
		getNotificationFeed,
		type ForvenNotification,
	} from '$lib/api';
	import { triggerHeartbeat } from '$lib/stores/heartbeat';
	import { removeAcknowledgedNotifications } from '$lib/stores/toasts';
	import { createRealtimeRefresh, type RealtimeRefreshController } from '$lib/utils/realtime';
	import {
		loadLastSeenNotificationId,
		persistLastSeenNotificationId,
		splitBySeenBaseline,
	} from '$lib/utils/notificationSeen';

	// Same page size as the nav-badge summary (get_actionable_notification_summary
	// limit=50) so the inbox is exactly what the badge counted.
	const FETCH_LIMIT = 50;
	const LOG_PAGE_SIZE = 50;
	const REFRESH_FALLBACK_MS = 60_000;

	type Tab = 'inbox' | 'log';
	let activeTab: Tab = 'inbox';

	let items: ForvenNotification[] = [];
	let loading = true;
	let error = '';
	let ackInFlight = new Set<number>();
	let ackAllInFlight = false;
	let expanded = new Set<number>();
	let poller: RealtimeRefreshController | null = null;

	// New-since-last-visit baseline: captured once on mount, so items streaming
	// in while the page is open still count as NEW; the next visit resets it.
	// 0 = first-ever visit → nothing is "new", just establish the baseline.
	let seenBaseline = 0;

	let logItems: ForvenNotification[] = [];
	let logLoading = false;
	let logLoadingMore = false;
	let logHasMore = false;
	let logError = '';

	function severityChip(severity: string): string {
		switch ((severity || '').toLowerCase()) {
			case 'critical':
				return 'text-red-400 border-red-900 bg-red-500/10';
			case 'fail':
				return 'text-red-400 border-red-900 bg-red-500/10';
			case 'warn':
				return 'text-yellow-400 border-yellow-900 bg-yellow-500/10';
			default:
				return 'text-sc-ink2 border-sc-line2 bg-sc-panel2';
		}
	}

	function severityDot(severity: string): string {
		switch ((severity || '').toLowerCase()) {
			case 'critical':
			case 'fail':
				return 'bg-red-500';
			case 'warn':
				return 'bg-yellow-400';
			default:
				return 'bg-sc-line2';
		}
	}

	function formatTimestamp(value: string | null | undefined): string {
		if (!value) return '—';
		const dt = new Date(value);
		return Number.isNaN(dt.getTime()) ? value : dt.toLocaleString();
	}

	function toggleExpanded(id: number) {
		const next = new Set(expanded);
		if (next.has(id)) next.delete(id);
		else next.add(id);
		expanded = next;
	}

	let readVersion = 0;
	let logVersion = 0;
	let sourceRevision = 0;
	let inboxScope: string | null | undefined;
	let logScope: string | null | undefined;
	// A feed requested before an acknowledgement may arrive after it.
	let acknowledgedDuringRead = new Map<number, string>();
	let lastRead: Date | null = null;

	function clearLog() {
		++logVersion;
		logScope = undefined;
		logItems = [];
		logHasMore = false;
		logLoadingMore = false;
	}

	function handleDisconnect() {
		++sourceRevision;
		++readVersion;
		inboxScope = undefined;
		items = [];
		expanded = new Set();
		ackInFlight = new Set();
		ackAllInFlight = false;
		lastRead = null;
		loading = false;
		error = 'The connection changed. Refresh to verify the notifications.';
		clearLog();
		logLoading = false;
		logError = error;
	}

	function handleReconnect() {
		if (activeTab === 'log') void loadLog(true);
	}

	async function refreshInbox(): Promise<void> {
		const version = ++readVersion;
		acknowledgedDuringRead = new Map();
		if (!lastRead) loading = true;
		try {
			const feed = await getNotificationFeed({ limit: FETCH_LIMIT, actionable: true });
			if (version !== readVersion) return;
			const scope = feed.notification_scope || null;
			if (inboxScope !== scope) {
				++sourceRevision;
				inboxScope = scope;
				seenBaseline = loadLastSeenNotificationId(scope);
				expanded = new Set();
				ackInFlight = new Set();
				ackAllInFlight = false;
				if (logScope !== undefined && logScope !== scope) {
					clearLog();
					if (activeTab === 'log') void loadLog(true);
				}
			}
			lastRead = new Date();
			items = (feed.items ?? []).filter(item => !item.ack_token || acknowledgedDuringRead.get(item.id) !== item.ack_token);
			error = '';
			const maxId = items.reduce((acc, item) => Math.max(acc, item.id), 0);
			if (seenBaseline === 0 && maxId > 0) {
				// First-ever visit: establish the baseline without flagging history.
				seenBaseline = maxId;
			}
			persistLastSeenNotificationId(maxId, scope);
		} catch (err) {
			if (version === readVersion) error = err instanceof Error ? err.message : 'Failed to load notifications.';
		} finally {
			if (version === readVersion) loading = false;
		}
	}

	async function loadLog(reset: boolean): Promise<void> {
		if (!reset && (logLoading || logLoadingMore || !logHasMore)) return;
		const version = ++logVersion;
		logError = '';
		if (reset) {
			logLoading = true;
			logLoadingMore = false;
		} else {
			logLoadingMore = true;
		}
		try {
			const beforeId = reset ? undefined : logItems[logItems.length - 1]?.id;
			const feed = await getNotificationFeed({ limit: LOG_PAGE_SIZE, before_id: beforeId });
			if (version !== logVersion) return;
			const scope = feed.notification_scope || null;
			if (!reset && logScope !== scope) {
				clearLog();
				void loadLog(true);
				return;
			}
			logScope = scope;
			const page = feed.items ?? [];
			logItems = reset ? page : [...logItems, ...page];
			logHasMore = page.length >= LOG_PAGE_SIZE;
		} catch (err) {
			if (version !== logVersion) return;
			logError = err instanceof Error ? err.message : 'Failed to load the notification log.';
		} finally {
			if (version === logVersion) {
				logLoading = false;
				logLoadingMore = false;
			}
		}
	}

	function switchTab(tab: Tab): void {
		if (activeTab === tab) return;
		activeTab = tab;
		if (tab === 'log') void loadLog(true);
	}

	function removeAcknowledged(ids: number[], tokens: Record<number, string>) {
		for (const id of ids) acknowledgedDuringRead.set(id, tokens[id]);
		items = items.filter(item => !item.ack_token || acknowledgedDuringRead.get(item.id) !== item.ack_token);
		removeAcknowledgedNotifications(ids, tokens);
		if (activeTab === 'log') void loadLog(true);
		triggerHeartbeat();
	}

	async function handleAcknowledge(notification: ForvenNotification): Promise<void> {
		if (ackAllInFlight || ackInFlight.has(notification.id) || !items.includes(notification)) return;
		const token = notification.ack_token;
		if (!token) {
			await refreshInbox();
			error ||= 'Verify the current notification before acknowledging it.';
			return;
		}
		const revision = sourceRevision;
		ackInFlight = new Set(ackInFlight).add(notification.id);
		error = '';
		try {
			const result = await acknowledgeNotification(notification.id, token);
			if (revision !== sourceRevision) return;
			if (!result.ok || result.item?.id !== notification.id || result.item.status !== 'acknowledged') {
				throw new Error('Acknowledgement was not confirmed.');
			}
			removeAcknowledged([notification.id], { [notification.id]: token });
		} catch (err) {
			if (revision === sourceRevision) error = `Acknowledge of #${notification.id} failed: ${err instanceof Error ? err.message : 'unknown error'}`;
		} finally {
			if (revision === sourceRevision) {
				const next = new Set(ackInFlight);
				next.delete(notification.id);
				ackInFlight = next;
			}
		}
	}

	async function handleAcknowledgeAll(): Promise<void> {
		if (ackAllInFlight || ackInFlight.size > 0 || items.length === 0) return;
		if (items.some(item => !item.ack_token)) {
			await refreshInbox();
			error ||= 'Verify the current notifications before acknowledging them.';
			return;
		}
		const revision = sourceRevision;
		ackAllInFlight = true;
		error = '';
		const ids = items.map((item) => item.id);
		const tokens = Object.fromEntries(items.map(item => [item.id, item.ack_token!]));
		try {
			const result = await acknowledgeNotifications(ids, tokens);
			if (revision !== sourceRevision) return;
			const confirmed = new Set(result.ok ? result.items.filter(item => item.status === 'acknowledged').map(item => item.id) : []);
			removeAcknowledged(ids.filter(id => confirmed.has(id)), tokens);
			if (ids.some(id => !confirmed.has(id))) throw new Error('Some acknowledgements were not confirmed.');
		} catch (err) {
			if (revision === sourceRevision) error = `Acknowledge all failed: ${err instanceof Error ? err.message : 'unknown error'}`;
		} finally {
			if (revision === sourceRevision) ackAllInFlight = false;
		}
	}

	onMount(() => {
		window.addEventListener('forven:disconnected', handleDisconnect);
		window.addEventListener('forven:reconnected', handleReconnect);
		poller = createRealtimeRefresh(refreshInbox, {
			fallbackMs: REFRESH_FALLBACK_MS,
			pollWhenWsOfflineOnly: false,
			wsEvents: ['notification', 'risk_alert', 'approval_created', 'approval_resolved', 'task_failed', 'kill_switch_activated', 'kill_switch_cleared'],
			wsDebounceMs: 1_500,
		});
		poller.start();
	});

	onDestroy(() => {
		++readVersion;
		++logVersion;
		++sourceRevision;
		if (typeof window !== 'undefined') {
			window.removeEventListener('forven:disconnected', handleDisconnect);
			window.removeEventListener('forven:reconnected', handleReconnect);
		}
		poller?.stop();
		poller = null;
	});

	$: inboxSplit = splitBySeenBaseline(items, seenBaseline);
	$: inboxEntries = [
		...inboxSplit.fresh.map((item) => ({ item, isNew: true })),
		...inboxSplit.earlier.map((item) => ({ item, isNew: false })),
	];
</script>

<div class="rounded-md border border-sc-line bg-sc-panel">
	<div class="work-card-heading">
		<div class="flex flex-wrap items-center gap-2 sm:gap-4">
			<h2 class="text-[14px] font-semibold text-sc-ink2">Notifications</h2>
			<div class="flex items-center gap-1">
				<button
					class="rounded-md text-[12px] px-2 py-1 border transition-colors {activeTab === 'inbox'
						? 'border-sc-ink text-sc-ink bg-sc-raise'
						: 'border-sc-line2 text-sc-ink3 hover:text-sc-ink'}"
					on:click={() => switchTab('inbox')}
				>
					Inbox
					{#if items.length > 0}
						<span class="ml-1 text-[10px] font-bold px-1.5 {inboxSplit.fresh.length > 0 ? 'bg-red-500 text-sc-ink' : 'bg-sc-line2 text-sc-ink2'}">{items.length}</span>
					{/if}
				</button>
				<button
					class="rounded-md text-[12px] px-2 py-1 border transition-colors {activeTab === 'log'
						? 'border-sc-ink text-sc-ink bg-sc-raise'
						: 'border-sc-line2 text-sc-ink3 hover:text-sc-ink'}"
					on:click={() => switchTab('log')}
				>
					Log
				</button>
			</div>
		</div>
		{#if activeTab === 'inbox' && items.length > 0}
			<button
				class="rounded-md text-[12px] border border-sc-line2 px-3 py-1.5 text-sc-ink2 hover:text-sc-ink hover:border-sc-line2 transition-colors disabled:opacity-60"
				on:click={() => void handleAcknowledgeAll()}
				disabled={ackAllInFlight || ackInFlight.size > 0}
				title="Mark every listed notification as acknowledged"
			>
				{ackAllInFlight ? 'Acknowledging…' : 'Acknowledge all'}
			</button>
		{/if}
	</div>

	{#if activeTab === 'inbox'}
		{#if error}
			<div role="alert" class="px-4 py-3 text-xs text-red-400 border-b border-sc-line">
				{error} {#if lastRead}Last checked at {lastRead.toLocaleTimeString()}.{/if}
				<button type="button" class="underline" disabled={loading} on:click={() => void refreshInbox()}>Retry</button>
			</div>
		{/if}

		{#if loading}
			<div class="px-4 py-6 text-center text-xs text-sc-ink3">Loading notifications…</div>
		{:else if items.length === 0 && !error}
			<div class="px-4 py-6 text-center text-xs text-sc-ink3">
				No actionable notifications. Recovered health alerts are in the log.
			</div>
		{:else}
			<div class="divide-y divide-sc-line">
				{#each inboxEntries as entry, i (entry.item.id)}
					{@const item = entry.item}
					{@const isOpen = expanded.has(item.id)}
					{#if i > 0 && !entry.isNew && inboxEntries[i - 1].isNew}
						<div class="px-4 py-1.5 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 bg-sc-panel">
							Seen on an earlier visit
						</div>
					{/if}
					<div class="px-4 py-3 {entry.isNew ? 'border-l-2 border-l-sc-ink bg-sc-ink/[0.02]' : ''}">
						<div class="flex items-start justify-between gap-4">
							<button
								class="flex items-start gap-3 min-w-0 text-left flex-1"
								on:click={() => toggleExpanded(item.id)}
								aria-expanded={isOpen}
							>
								<span class="mt-1 inline-block w-2 h-2 rounded-full shrink-0 {severityDot(item.severity)}"></span>
								<div class="min-w-0">
									<div class="text-xs font-bold text-sc-ink truncate">
										{#if entry.isNew}
											<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink border border-sc-line2 px-1 py-px mr-1.5 align-middle">New</span>
										{/if}
										{item.title}
									</div>
									{#if item.summary}
										<div class="text-[11px] text-sc-ink2 mt-0.5 {isOpen ? '' : 'truncate'}">{item.summary}</div>
									{/if}
									<div class="text-[10px] text-sc-ink3 mt-0.5">
										{item.source} · {item.event_type} · {formatTimestamp(item.created_at)}
									</div>
								</div>
							</button>
							<div class="flex items-center gap-2 shrink-0">
								<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] px-2 py-0.5 border {severityChip(item.severity)}">
									{item.severity}
								</span>
								<button
									class="rounded-md text-[12px] border border-sc-line2 px-2 py-1 text-sc-ink2 hover:text-sc-ink hover:border-sc-line2 transition-colors disabled:opacity-60"
									on:click={() => void handleAcknowledge(item)}
									disabled={ackAllInFlight || ackInFlight.has(item.id)}
									title="Mark as acknowledged"
								>
									Ack
								</button>
							</div>
						</div>
						{#if isOpen}
							<NotificationDetails {item} />
						{/if}
					</div>
				{/each}
			</div>
		{/if}
	{:else}
		{#if logError}
			<div role="alert" class="px-4 py-3 text-xs text-red-400 border-b border-sc-line">
				{logError}
				<button type="button" class="underline" disabled={logLoading} on:click={() => void loadLog(true)}>Retry log</button>
			</div>
		{/if}

		{#if logLoading}
			<div class="px-4 py-6 text-center text-xs text-sc-ink3">Loading log…</div>
		{:else if logItems.length === 0 && !logError}
			<div class="px-4 py-6 text-center text-xs text-sc-ink3">No notifications recorded yet.</div>
		{:else}
			<div class="divide-y divide-sc-line">
				{#each logItems as item (item.id)}
					{@const isOpen = expanded.has(item.id)}
					{@const acked = Boolean(item.acknowledged_at)}
					{@const recovered = Boolean(item.recovered_at)}
					<div class="px-4 py-2.5 {acked ? 'opacity-50' : ''}">
						<div class="flex items-start justify-between gap-4">
							<button
								class="flex items-start gap-3 min-w-0 text-left flex-1"
								on:click={() => toggleExpanded(item.id)}
								aria-expanded={isOpen}
							>
								<span class="mt-1 inline-block w-2 h-2 rounded-full shrink-0 {recovered ? 'bg-emerald-500' : severityDot(item.severity)}"></span>
								<div class="min-w-0">
									<div class="text-xs font-bold text-sc-ink truncate">{item.title}</div>
									{#if item.summary}
										<div class="text-[11px] text-sc-ink2 mt-0.5 {isOpen ? '' : 'truncate'}">{item.summary}</div>
									{/if}
									<div class="text-[10px] text-sc-ink3 mt-0.5">
										{item.source} · {item.event_type} · {formatTimestamp(item.created_at)}
										{#if recovered}
											· <span class="text-emerald-400">Recovered {formatTimestamp(item.recovered_at)}</span>
										{/if}
										{#if acked}
											· acked {formatTimestamp(item.acknowledged_at)}
										{/if}
									</div>
								</div>
							</button>
							<span class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] px-2 py-0.5 border shrink-0 {recovered ? 'text-emerald-400 border-emerald-900 bg-emerald-500/10' : severityChip(item.severity)}">
								{recovered ? 'Recovered' : item.severity}
							</span>
						</div>
						{#if isOpen}
							<NotificationDetails {item} />
						{/if}
					</div>
				{/each}
			</div>
			{#if logHasMore}
				<div class="px-4 py-3 border-t border-sc-line text-center">
					<button
						class="rounded-md text-[12px] border border-sc-line2 px-3 py-1.5 text-sc-ink2 hover:text-sc-ink hover:border-sc-line2 transition-colors disabled:opacity-60"
						on:click={() => void loadLog(false)}
						disabled={logLoadingMore}
					>
						{logLoadingMore ? 'Loading…' : 'Load older'}
					</button>
				</div>
			{/if}
		{/if}
	{/if}
</div>
