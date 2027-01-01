<script lang="ts">
	import { onDestroy, tick } from 'svelte';
	import { getTaskTranscript, type TaskTranscriptMessage } from '$lib/api';
	import type { AgentWorkspace, FleetAgent, FleetRunning } from '$lib/api/agentsHub';
	import { createPoller } from '$lib/utils/polling';
	import { fmtSeconds, fmtTokens } from '$lib/utils/agentsHub/format';
	import { ago, parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import { traceEntries, tracePreview, type TraceEntry } from '$lib/components/tasks/taskTrace';
	import AgentIcon from './AgentIcon.svelte';

	export let agent: FleetAgent;
	export let workspace: AgentWorkspace | null = null;
	export let now = Date.now();

	type FeedMode = 'transcript' | 'tools';

	interface TargetRun {
		displayId: string;
		title: string;
		status: string;
		startedAt: string | null;
		completedAt: string | null;
		isLive: boolean;
		isBrain: boolean;
	}

	const POLL_INTERVAL_MS = 3000;

	let mode: FeedMode = 'transcript';
	let selectedRunningId: string | null = null;
	let paused = false;
	let autoFollow = true;
	let loading = false;
	let error: string | null = null;
	let messages: TaskTranscriptMessage[] = [];
	let toolCalls: Array<Record<string, unknown>> = [];
	let expanded = new Set<string>();
	let lastUpdatedAt: number | null = null;
	let feedContainer: HTMLOListElement | null = null;

	let activeTargetId: string | null = null;
	let wasLive = false;
	let revision = 0;
	let lastEntryCount = 0;

	function resolveTarget(currentAgent: FleetAgent, currentWorkspace: AgentWorkspace | null, pickedId: string | null): TargetRun | null {
		const running = currentAgent.running ?? [];
		if (running.length > 0) {
			const chosen: FleetRunning = running.find((run) => run.display_id === pickedId) ?? running[0];
			return {
				displayId: chosen.display_id,
				title: chosen.title || chosen.type || chosen.display_id,
				status: 'running',
				startedAt: chosen.started_at,
				completedAt: null,
				isLive: true,
				isBrain: currentAgent.id === 'brain' || chosen.display_id.startsWith('B'),
			};
		}
		if (currentAgent.last?.display_id) {
			return {
				displayId: currentAgent.last.display_id,
				title: currentAgent.last.title || currentAgent.last.type || currentAgent.last.display_id,
				status: currentAgent.last.status,
				startedAt: null,
				completedAt: currentAgent.last.completed_at,
				isLive: false,
				isBrain: currentAgent.id === 'brain' || currentAgent.last.display_id.startsWith('B'),
			};
		}
		const latestRun = currentWorkspace?.runs?.find((run) => run.display_id);
		if (latestRun?.display_id) {
			return {
				displayId: latestRun.display_id,
				title: latestRun.title || latestRun.type || latestRun.display_id,
				status: latestRun.status,
				startedAt: latestRun.started_at,
				completedAt: latestRun.completed_at,
				isLive: latestRun.status.toLowerCase() === 'running',
				isBrain: currentAgent.id === 'brain' || latestRun.display_id.startsWith('B'),
			};
		}
		return null;
	}

	$: target = resolveTarget(agent, workspace, selectedRunningId);
	$: targetId = target?.displayId ?? null;
	$: isLive = Boolean(target?.isLive);

	$: entries = traceEntries(mode, messages, toolCalls, []);
	$: totalTokens = messages.reduce((sum, msg) => sum + (msg.input_tokens ?? 0) + (msg.output_tokens ?? 0), 0);
	$: latestRound = messages.reduce((max, msg) => (msg.tool_round != null && msg.tool_round + 1 > max ? msg.tool_round + 1 : max), 0);
	$: elapsedSeconds = (() => {
		if (!target?.startedAt || !target.isLive) return null;
		const start = parseUtc(target.startedAt);
		return start !== null && now >= start ? (now - start) / 1000 : null;
	})();

	async function fetchFeed(silent = false) {
		const id = targetId;
		if (!id) return;
		const req = ++revision;
		if (!silent) {
			loading = true;
			error = null;
		}
		try {
			const data = await getTaskTranscript(id);
			if (req !== revision) return;
			messages = Array.isArray(data.messages) ? data.messages : [];
			toolCalls = Array.isArray(data.tool_calls) ? data.tool_calls : [];
			error = null;
			lastUpdatedAt = Date.now();
		} catch (err) {
			if (req !== revision) return;
			if (!silent || messages.length === 0) {
				error = err instanceof Error ? err.message : 'Could not load live transcript.';
			}
		} finally {
			if (req === revision) loading = false;
		}
	}

	const poller = createPoller(() => fetchFeed(true), POLL_INTERVAL_MS, false);

	$: if (targetId !== activeTargetId) {
		activeTargetId = targetId;
		revision += 1;
		messages = [];
		toolCalls = [];
		expanded = new Set();
		error = null;
		lastEntryCount = 0;
		lastUpdatedAt = null;
		if (targetId) {
			void fetchFeed(false);
		}
	}

	$: {
		if (targetId && isLive && !paused) {
			if (!poller.running) poller.start();
		} else {
			if (poller.running) poller.stop();
			// Fetch once more when a watched run transitions from live -> finished.
			if (wasLive && !isLive && targetId) {
				void fetchFeed(true);
			}
		}
		wasLive = isLive;
	}

	$: if (entries.length !== lastEntryCount) {
		const grew = entries.length > lastEntryCount;
		lastEntryCount = entries.length;
		if (grew && autoFollow && feedContainer) {
			void tick().then(() => {
				if (feedContainer) feedContainer.scrollTop = feedContainer.scrollHeight;
			});
		}
	}

	function toggleStep(key: string) {
		const next = new Set(expanded);
		if (next.has(key)) next.delete(key);
		else next.add(key);
		expanded = next;
	}

	function roleTone(entry: TraceEntry): string {
		if (entry.error) return 'tone-error';
		if (mode === 'tools' || entry.group === 'Tool') return 'tone-tool';
		if (entry.group === 'Assistant') return 'tone-assistant';
		if (entry.group === 'Event') return 'tone-event';
		return 'tone-prompt';
	}

	onDestroy(() => {
		revision += 1;
		poller.stop();
	});
</script>

<section class="live-feed" data-testid="agent-live-feed" aria-label="Live activity feed">
	{#if !target}
		<div class="empty-state">
			<span class="empty-dot" aria-hidden="true"></span>
			<h3>No active run</h3>
			<p>{agent.name} is {agent.enabled ? 'idle' : 'paused'} and has no recent run transcript to show yet. When it starts a run, its turns and tool calls appear here live.</p>
		</div>
	{:else}
		<header class="feed-header">
			<div class="feed-title-row">
				<span class="live-badge" class:active={isLive && !paused} class:paused={isLive && paused}>
					<i aria-hidden="true"></i>
					{#if isLive}
						{paused ? 'Paused' : 'Live'}
					{:else}
						Last run · {target.status}
					{/if}
				</span>
				<span class="run-id">{target.displayId}</span>
				{#if elapsedSeconds !== null}
					<span class="meta-pill">{fmtSeconds(elapsedSeconds)}</span>
				{:else if target.completedAt}
					<span class="meta-pill" title={shortDateTime(target.completedAt)}>{ago(target.completedAt, now)}</span>
				{/if}
				{#if target.isBrain}
					<a class="full-link" href="/brain">Open Brain <AgentIcon name="chevron" size={13} /></a>
				{:else}
					<a class="full-link" href={`/tasks/${encodeURIComponent(target.displayId)}?returnTo=%2Fagents`}>Full run <AgentIcon name="chevron" size={13} /></a>
				{/if}
			</div>

			<p class="run-title">{target.title}</p>

			{#if (agent.running?.length ?? 0) > 1}
				<div class="run-picker" role="group" aria-label="Active runs">
					{#each agent.running as run (run.display_id)}
						<button
							type="button"
							class:selected={target.displayId === run.display_id}
							on:click={() => (selectedRunningId = run.display_id)}
						>
							{run.display_id} · {run.title || run.type || 'Run'}
						</button>
					{/each}
				</div>
			{/if}

			<div class="feed-controls">
				<div class="mode-switch" role="tablist" aria-label="Feed view">
					<button type="button" role="tab" aria-selected={mode === 'transcript'} on:click={() => (mode = 'transcript')}>
						Stream ({messages.length})
					</button>
					<button type="button" role="tab" aria-selected={mode === 'tools'} on:click={() => (mode = 'tools')}>
						Tools ({toolCalls.length})
					</button>
				</div>

				<div class="control-stats">
					{#if latestRound > 0}<span>Round {latestRound}</span>{/if}
					{#if totalTokens > 0}<span>{fmtTokens(totalTokens)} tok</span>{/if}
				</div>

				<div class="control-actions">
					<label class="follow-toggle">
						<input type="checkbox" bind:checked={autoFollow} />
						<span>Auto-scroll</span>
					</label>
					{#if isLive}
						<button type="button" class="ctrl-btn" on:click={() => (paused = !paused)}>
							{paused ? 'Resume' : 'Pause'}
						</button>
					{/if}
					<button type="button" class="ctrl-btn" disabled={loading} on:click={() => void fetchFeed(false)}>
						{loading ? 'Loading…' : 'Refresh'}
					</button>
				</div>
			</div>
		</header>

		{#if error}
			<p class="feed-status error" role="alert">{error}</p>
		{/if}

		{#if loading && entries.length === 0}
			<p class="feed-status" aria-busy="true">Loading live feed…</p>
		{:else if entries.length === 0}
			<div class="feed-status">
				{#if isLive}
					<p class="listening"><i aria-hidden="true"></i> Waiting for the first turn or tool call…</p>
				{:else}
					<p>No {mode === 'tools' ? 'tool calls' : 'transcript entries'} were recorded for {target.displayId}.</p>
				{/if}
			</div>
		{:else}
			<ol class="feed-list" bind:this={feedContainer}>
				{#each entries as entry (entry.key)}
					{@const open = expanded.has(entry.key)}
					{@const preview = tracePreview(entry, '')}
					<li class={roleTone(entry)} class:open>
						<button
							type="button"
							class="feed-step"
							aria-expanded={open}
							data-testid={'live-step-' + entry.step}
							on:click={() => toggleStep(entry.key)}
						>
							<span class="step-num">#{entry.step}</span>
							<span class="step-main">
								<span class="step-head">
									<strong class="step-title">{entry.title}</strong>
									{#if entry.error}<span class="step-err">Error</span>{/if}
									{#if entry.meta}<span class="step-meta">{entry.meta}</span>{/if}
									{#if entry.time}<time>{entry.time.replace(' UTC', '')}</time>{/if}
								</span>
								{#if !open && preview}
									<span class="step-preview">{preview}</span>
								{/if}
							</span>
							<span class="step-arrow"><AgentIcon name="chevron" size={14} /></span>
						</button>
						{#if open}
							<div class="step-body">
								{#each entry.fields as field (field.name)}
									{#if field.name === 'Reasoning'}
										<details>
											<summary>{field.name}</summary>
											<pre class:prose={field.prose}>{field.value}</pre>
										</details>
									{:else}
										<div class:fault={field.name === 'Error'}>
											<h4>{field.name}</h4>
											<pre class:prose={field.prose}>{field.value}</pre>
										</div>
									{/if}
								{:else}
									<p class="no-detail">No additional details recorded.</p>
								{/each}
							</div>
						{/if}
					</li>
				{/each}
			</ol>
			{#if isLive && !paused}
				<footer class="feed-footer">
					<span class="listening"><i aria-hidden="true"></i> Streaming updates every 3s</span>
					{#if lastUpdatedAt}
						<span>Updated {ago(new Date(lastUpdatedAt).toISOString(), now)}</span>
					{/if}
				</footer>
			{/if}
		{/if}
	{/if}
</section>

<style>
	.live-feed {
		display: flex;
		flex-direction: column;
		min-width: 0;
		background: #101a29;
		border: 1px solid #253146;
		border-radius: 14px;
		overflow: hidden;
		font-variant-numeric: tabular-nums;
	}
	.empty-state {
		padding: 36px 22px;
		text-align: center;
		color: #a4b5cc;
	}
	.empty-state h3 {
		margin: 10px 0 6px;
		font-size: 15px;
		font-weight: 600;
		color: #e9f1fe;
	}
	.empty-state p {
		margin: 0 auto;
		max-width: 440px;
		font-size: 13px;
		line-height: 1.55;
	}
	.empty-dot {
		display: inline-block;
		width: 10px;
		height: 10px;
		border-radius: 50%;
		background: #4e6380;
	}
	.feed-header {
		padding: 14px 16px;
		border-bottom: 1px solid #253146;
		background: #0d1624;
		display: grid;
		gap: 10px;
	}
	.feed-title-row {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 8px;
	}
	.live-badge {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		padding: 2px 8px;
		border-radius: 7px;
		font-size: 11.5px;
		font-weight: 600;
		color: #a4b5cc;
		background: #182437;
	}
	.live-badge i {
		display: inline-block;
		width: 6px;
		height: 6px;
		border-radius: 50%;
		background: currentColor;
	}
	.live-badge.active {
		color: #56dfbe;
		background: #56dfbe18;
	}
	.live-badge.active i {
		box-shadow: 0 0 8px #56dfbe;
		animation: pulse 1.8s ease-in-out infinite;
	}
	.live-badge.paused {
		color: #e7b24a;
		background: #e7b24a18;
	}
	.run-id {
		font-family: 'IBM Plex Mono', ui-monospace, monospace;
		font-size: 12px;
		color: #8dbfff;
	}
	.meta-pill {
		font-size: 12px;
		color: #a4b5cc;
	}
	.full-link {
		margin-left: auto;
		display: inline-flex;
		align-items: center;
		gap: 3px;
		font-size: 12.5px;
		font-weight: 500;
		color: #8dbfff;
	}
	.full-link:hover {
		text-decoration: underline;
		text-underline-offset: 3px;
	}
	.run-title {
		margin: 0;
		font-size: 13.5px;
		font-weight: 550;
		color: #e9f1fe;
		line-height: 1.4;
	}
	.run-picker {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.run-picker button {
		max-width: 100%;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 11.5px;
		padding: 4px 9px;
		border-radius: 7px;
		border: 1px solid #2b3b53;
		background: #101a29;
		color: #a4b5cc;
	}
	.run-picker button.selected {
		border-color: #8dbfff;
		color: #e9f1fe;
		background: #1a2a42;
	}
	.feed-controls {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 10px;
	}
	.mode-switch {
		display: inline-flex;
		border: 1px solid #253146;
		background: #080e18;
		border-radius: 8px;
		padding: 2px;
		gap: 2px;
	}
	.mode-switch button {
		padding: 4px 10px;
		border-radius: 6px;
		font-size: 12px;
		font-weight: 500;
		color: #a4b5cc;
	}
	.mode-switch button[aria-selected='true'] {
		background: #21314a;
		color: #e9f1fe;
	}
	.control-stats {
		display: flex;
		gap: 8px;
		font-size: 11.5px;
		color: #8fa5c2;
	}
	.control-actions {
		margin-left: auto;
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 8px;
	}
	.follow-toggle {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 12px;
		color: #a4b5cc;
		cursor: pointer;
	}
	.follow-toggle input {
		accent-color: #8dbfff;
	}
	.ctrl-btn {
		padding: 4px 10px;
		border-radius: 7px;
		border: 1px solid #2b3b53;
		background: #162236;
		color: #c9d7eb;
		font-size: 12px;
		font-weight: 500;
	}
	.ctrl-btn:enabled:hover {
		background: #21304a;
		color: #fff;
	}
	.ctrl-btn:disabled {
		opacity: 0.5;
	}
	.feed-status {
		padding: 24px 16px;
		text-align: center;
		font-size: 13px;
		color: #a4b5cc;
	}
	.feed-status.error {
		color: #ffad9f;
		padding: 10px 16px;
		text-align: left;
		border-bottom: 1px solid #253146;
	}
	.listening {
		display: inline-flex;
		align-items: center;
		gap: 7px;
		margin: 0;
		color: #a4b5cc;
	}
	.listening i {
		display: inline-block;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: #56dfbe;
		animation: pulse 1.8s ease-in-out infinite;
	}
	.feed-list {
		list-style: none;
		margin: 0;
		padding: 0;
		max-height: 60vh;
		overflow-y: auto;
	}
	.feed-list li {
		border-top: 1px solid #1f2b3f;
	}
	.feed-list li:first-child {
		border-top: none;
	}
	.feed-step {
		display: grid;
		width: 100%;
		grid-template-columns: 34px minmax(0, 1fr) 14px;
		align-items: start;
		gap: 9px;
		padding: 11px 14px;
		text-align: left;
		color: #c7d4e6;
	}
	.feed-step:hover {
		background: #162337;
	}
	.step-num {
		font-size: 11px;
		font-family: 'IBM Plex Mono', ui-monospace, monospace;
		text-align: center;
		border-radius: 5px;
		padding: 2px 3px;
		background: #1b283d;
		color: #a4b5cc;
	}
	.tone-assistant .step-num { background: #192d47; color: #8dbfff; }
	.tone-tool .step-num { background: #143330; color: #56dfbe; }
	.tone-event .step-num { background: #362c18; color: #e7b24a; }
	.tone-error .step-num { background: #3c232c; color: #ffaaa2; }
	.step-main {
		min-width: 0;
	}
	.step-head {
		display: flex;
		flex-wrap: wrap;
		align-items: baseline;
		gap: 4px 8px;
		font-size: 11.5px;
		color: #8fa5c2;
	}
	.step-title {
		font-size: 13px;
		font-weight: 550;
		color: #e9f1fe;
	}
	.step-err {
		border-radius: 4px;
		padding: 0 6px;
		background: #3c232c;
		color: #ffaaa2;
		font-weight: 500;
	}
	.step-head time {
		margin-left: auto;
		font-family: 'IBM Plex Mono', ui-monospace, monospace;
		font-size: 11px;
	}
	.step-preview {
		display: -webkit-box;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		-webkit-box-orient: vertical;
		overflow: hidden;
		margin-top: 3px;
		font-size: 12px;
		line-height: 1.45;
		color: #adbed4;
	}
	.tone-error .step-preview { color: #ffaaa2; }
	.step-arrow {
		margin-top: 3px;
		color: #8fa5c2;
		transition: transform 0.12s ease;
	}
	.feed-step[aria-expanded='true'] .step-arrow {
		transform: rotate(90deg);
	}
	.step-body {
		display: grid;
		gap: 10px;
		padding: 0 16px 14px 57px;
	}
	.step-body h4, .step-body summary {
		margin: 0;
		font-size: 11.5px;
		font-weight: 550;
		color: #9dc2f0;
	}
	.step-body summary { cursor: pointer; }
	.step-body pre {
		margin: 4px 0 0;
		padding: 10px 12px;
		border-radius: 8px;
		border: 1px solid #233044;
		background: #0a111c;
		color: #d1dff0;
		font-family: 'IBM Plex Mono', ui-monospace, monospace;
		font-size: 11.5px;
		line-height: 1.55;
		max-height: 36vh;
		overflow: auto;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
	}
	.step-body pre.prose {
		font-family: inherit;
		font-size: 12.5px;
	}
	.step-body .fault h4, .step-body .fault pre { color: #ffaaa2; }
	.no-detail { margin: 0; font-size: 12px; color: #8fa5c2; }
	.feed-footer {
		display: flex;
		flex-wrap: wrap;
		justify-content: space-between;
		gap: 8px;
		padding: 9px 14px;
		border-top: 1px solid #253146;
		background: #0d1624;
		font-size: 11.5px;
		color: #8fa5c2;
	}
	@keyframes pulse {
		0%, 100% { opacity: 1; }
		50% { opacity: 0.35; }
	}
</style>
