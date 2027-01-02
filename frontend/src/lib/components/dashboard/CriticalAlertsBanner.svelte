<script lang="ts">
	/**
	 * Thin banner at the top of the dashboard surfacing critical health alerts
	 * (GET /api/health/alerts?severity=critical). A connection failure leaves
	 * previously received alerts visible with their status unverified.
	 *
	 * The endpoint only returns alerts whose condition still holds, so the
	 * banner clears by itself on recovery. Dismiss hides the current alerts;
	 * any new alert brings the banner back.
	 */
	import { onMount } from 'svelte';
	import { ApiError } from '$lib/api/core';
	import { createRealtimeRefresh } from '$lib/utils/realtime';
	import {
		getCriticalHealthAlerts,
		type HealthAlertItem,
	} from '$lib/api/dashboard';

	const REFRESH_MS = 30_000;
	const FETCH_LIMIT = 25;
	const DISMISSED_KEY = 'forven.criticalAlerts.dismissed';

	let fetched: HealthAlertItem[] = [];
	let dismissed = new Set<string>(readDismissed());
	let expanded = false;
	let stale = false;
	let disposed = false;

	$: alerts = fetched.filter((a) => !dismissed.has(alertKey(a)));
	$: latest = alerts[0] ?? null;
	$: restCount = Math.max(0, alerts.length - 1);

	function alertKey(a: HealthAlertItem): string {
		return `${a.component}|${a.message}|${a.timestamp}`;
	}

	function readDismissed(): string[] {
		try {
			const raw = localStorage.getItem(DISMISSED_KEY);
			const parsed = raw ? JSON.parse(raw) : [];
			return Array.isArray(parsed) ? parsed.map(String) : [];
		} catch {
			return [];
		}
	}

	function saveDismissed(keys: Set<string>): void {
		try {
			localStorage.setItem(DISMISSED_KEY, JSON.stringify([...keys]));
		} catch {
			// Storage unavailable: dismissal still holds for this page view.
		}
	}

	function dismiss(): void {
		// Keep only keys for alerts still being reported, so the stored list
		// never grows past the current set.
		const next = new Set(fetched.map(alertKey));
		dismissed = next;
		expanded = false;
		saveDismissed(next);
	}

	function formatRelative(iso: string): string {
		const ts = Date.parse(iso);
		if (!Number.isFinite(ts)) return '';
		const ageMin = Math.max(0, (Date.now() - ts) / 60000);
		if (ageMin < 1) return 'just now';
		if (ageMin < 60) return `${Math.round(ageMin)}m ago`;
		const ageH = ageMin / 60;
		if (ageH < 24) return `${Math.round(ageH)}h ago`;
		return `${Math.round(ageH / 24)}d ago`;
	}

	async function load(): Promise<void> {
		try {
			const res = await getCriticalHealthAlerts(FETCH_LIMIT);
			if (disposed) return;
			fetched = res.alerts;
			stale = false;
		} catch (error) {
			if (disposed) return;
			if (error instanceof ApiError && [401, 403].includes(error.status)) {
				fetched = [];
				expanded = false;
			}
			stale = true;
		}
	}

	onMount(() => {
		const updates = createRealtimeRefresh(load, {
			fallbackMs: REFRESH_MS, pollWhenWsOfflineOnly: false, wsEvents: [],
		});
		updates.start();
		return () => {
			disposed = true;
			updates.stop();
		};
	});
</script>

{#if latest}
	<div
		class="flex-shrink-0 rounded-xl border border-[#623541] bg-[#241923] text-[13px]"
		role="alert"
		data-testid="critical-alerts-banner"
	>
		<div class="flex flex-wrap items-center gap-x-2 gap-y-1.5 px-3 py-2 sm:px-4">
			<span class="border border-red-900 bg-red-500/10 px-1.5 py-px font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-red-300">
				Critical
			</span>
			<span class="font-bold text-red-300" data-testid="critical-alerts-count">
				{alerts.length} alert{alerts.length === 1 ? '' : 's'}
			</span>
			{#if stale}<span class="text-red-200">Current status unavailable</span>{/if}
			{#if latest.timestamp}
				<span class="whitespace-nowrap text-red-300">{formatRelative(latest.timestamp)}</span>
			{/if}
			<span class="min-w-0 basis-full text-red-200 [overflow-wrap:anywhere] md:basis-48 md:grow">
				{#if latest.component}<span class="font-mono text-red-300">{latest.component}</span> —{/if}
				{latest.message}
			</span>
			<button type="button"
				class="min-h-8 rounded-md border border-red-900 px-2 py-1 text-red-300 hover:bg-red-500/10"
				on:click={() => (expanded = !expanded)}
				aria-expanded={expanded}
				data-testid="critical-alerts-toggle">
				{expanded ? 'Show less' : restCount ? `+${restCount} more` : 'Details'}
			</button>
			<button type="button"
				class="min-h-8 rounded-md border border-red-900 px-2 py-1 text-red-300 hover:bg-red-500/10"
				on:click={dismiss}
				title="Hide these alerts. A new alert shows the banner again."
				data-testid="critical-alerts-dismiss">
				Dismiss
			</button>
		</div>
		{#if expanded}
			<ul class="max-h-52 divide-y divide-red-900/40 overflow-y-auto border-t border-red-900" data-testid="critical-alerts-list">
				{#each alerts as alert, index (alertKey(alert))}
					<li class="space-y-1 px-3 py-2 text-red-200 [overflow-wrap:anywhere] sm:px-4">
						{#if index > 0}
							<p>{#if alert.component}<span class="font-mono text-red-300">{alert.component}</span> —{/if} {alert.message}</p>
						{/if}
						{#if alert.timestamp && Number.isFinite(Date.parse(alert.timestamp))}
							<time class="block text-red-300" datetime={alert.timestamp}>{new Date(alert.timestamp).toLocaleString()}</time>
						{/if}
						{#if alert.action_taken}<p>{alert.action_taken}</p>{/if}
						{#if index === 0}<a href="/diagnostics" class="inline-block underline">Open diagnostics</a>{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</div>
{/if}
