<script lang="ts">
	import AgentAvatar from './AgentAvatar.svelte';
	import { agentIdentity } from '$lib/utils/agentsHub/identity';
	import AgentIcon from './AgentIcon.svelte';
	import { createEventDispatcher, onMount, tick } from 'svelte';
	import { beforeNavigate } from '$app/navigation';
	import {
		getAgentRow,
		getAgentWorkspace,
		renameAgent,
		type AgentWorkspace,
		type FleetAgent,
		type FleetWindow,
	} from '$lib/api/agentsHub';
	import { deleteForvenAgent, testForvenAgentDiscord, updateForvenAgent, updateForvenAgentDocument } from '$lib/api';
	import { grantMCPServer, listMCPGrants, listMCPServers, revokeMCPServer, type MCPGrant, type MCPServer } from '$lib/api/mcp';
	import { addToast } from '$lib/stores/processTracker';
	import { taskHref } from '$lib/utils/navigationLinks';
	import type { AttentionAction, AttentionItem } from '$lib/utils/agentsHub/attention';
	import { STATE_META, agentJob, providerLabel, canPause, fallbackNote, modelParts, stateLine, typeLabel } from '$lib/utils/agentsHub/agents';
	import { modelOf, providerOf, type FailoverContext } from '$lib/utils/agentsHub/failover';
	import { fmtSpend, fmtRate, fmtSeconds, fmtTokens, plural } from '$lib/utils/agentsHub/format';
	import { TONE_TEXT } from '$lib/utils/forge/status';
	import { ago, parseUtc, shortDateTime } from '$lib/utils/forge/time';
	import NeedsYouPanel from './NeedsYouPanel.svelte';
	import Sparkbars from './Sparkbars.svelte';
	import AgentLiveFeed from './AgentLiveFeed.svelte';

	export let agent: FleetAgent;
	export let attention: AttentionItem[] = [];
	export let attentionBusy: string | null = null;
	export let toggleBusy = false;
	export let window: FleetWindow = '24h';
	export let now = Date.now();
	export let autonomy: string | null = null;
	/** Fallback chains, backup and connected providers; null until loaded. */
	export let failover: FailoverContext | null = null;

	const dispatch = createEventDispatcher<{
		close: void;
		toggle: FleetAgent;
		action: { item: AttentionItem; action: AttentionAction };
		changed: void;
	}>();

	type Tab = 'overview' | 'live' | 'runs' | 'memory' | 'instructions' | 'tools' | 'settings';
	type DocKey = 'role' | 'soul' | 'agents';
	const TABS: Array<{ id: Tab; label: string; path: string }> = [
		{ id: 'overview', label: 'Overview', path: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z' },
		{ id: 'live', label: 'Live', path: 'M4.9 19.1a10 10 0 0 1 0-14.2M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4M19.1 4.9a10 10 0 0 1 0 14.2M12 12h.01' },
		{ id: 'runs', label: 'Runs', path: 'M2 12h5l3.5-9 4 18 3-9H22' },
		{ id: 'memory', label: 'Memory', path: 'M4 6c0-5 16-5 16 0S4 11 4 6v12c0 5 16 5 16 0V6M4 12c0 5 16 5 16 0' },
		{ id: 'instructions', label: 'Instructions', path: 'M5 3h10l4 4v14H5zM14 3v5h5M9 12h6m-6 4h5' },
		{ id: 'tools', label: 'Tools', path: 'M14 3a6 6 0 0 0-4 7.7L3.8 17a2.4 2.4 0 0 0 3.4 3.4l6.3-6.3a6 6 0 0 0 7.6-7l-4 4-4-4 4-4a6 6 0 0 0-3.1-.1Z' },
		{ id: 'settings', label: 'Settings', path: 'M4 6h8m4 0h4M4 12h2m4 0h10M4 18h10m4 0h2M12 4v4M8 10v4m8 2v4' },
	];
	const DOCS: Array<{ key: DocKey; file: string; label: string; help: string }> = [
		{ key: 'role', file: 'ROLE.md', label: 'Mandate', help: 'What this agent is for and how it works. Read first, at the start of every run.' },
		{ key: 'soul', file: 'SOUL.md', label: 'Identity', help: 'Who the agent is and the principles it holds to.' },
		{ key: 'agents', file: 'AGENTS.md', label: 'Operating guide', help: 'How to use its workspace, tools and teammates.' },
	];

	let tab: Tab = 'overview';
	let workspace: AgentWorkspace | null = null;
	let workspaceError: string | null = null;
	let workspaceLoading = false;

	let docKey: DocKey = 'role';
	let drafts: Record<DocKey, string> = { role: '', soul: '', agents: '' };
	let saved: Record<DocKey, string> = { role: '', soul: '', agents: '' };
	let docSaving = false;

	let servers: MCPServer[] = [];
	let grants: MCPGrant[] = [];
	let mcpLoaded = false;
	let mcpLoading = false;
	let mcpError: string | null = null;
	let mcpBusy: string | null = null;

	let nameDraft = agent.name;
	let savedName = agent.name;
	let nameSaving = false;
	let legacyToken: 'loading' | 'stored' | 'empty' | 'error' = 'loading';
	let confirmRemoval = false;
	let discordError = '';
	let discordSaving = false;
	let discordTesting = false;
	let deleting = false;
	let closeButton: HTMLButtonElement;
	let drawer: HTMLDivElement;
	let pane: HTMLDivElement;
	let chartWidth = 680;

	function selectTab(next: Tab) {
		confirmRemoval = false;
		tab = next;
		pane.scrollTop = 0;
	}

	$: meta = STATE_META[agent.state];
	$: job = agentJob(agent.id);
	$: model = modelParts(agent);
	$: fallback = fallbackNote(agent, failover);
	$: stats = agent.window;
	$: windowWords = window === '7d' ? 'the last 7 days' : 'the last 24 hours';
	$: types = Object.entries(stats.types);
	$: dirtyDocs = (Object.keys(drafts) as DocKey[]).filter((key) => drafts[key] !== saved[key]);
	$: activeDoc = DOCS.find((doc) => doc.key === docKey) ?? DOCS[0];
	// Once per visit to the tab: a failed load shows its error and waits for Reload.
	$: if (tab === 'tools' && !mcpLoaded && !mcpLoading && !mcpError) void loadMcp();
	$: grantedNames = new Set(grants.map((grant) => grant.server_name));

	async function loadWorkspace() {
		mcpError = null;
		mcpLoaded = false;
		workspaceLoading = true;
		workspaceError = null;
		try {
			const next = await getAgentWorkspace(agent.id);
			workspace = next;
			const docs = { role: next.documents?.role ?? '', soul: next.documents?.soul ?? '', agents: next.documents?.agents ?? '' };
			// Keep an edit in progress; refresh only the documents left untouched.
			for (const key of Object.keys(docs) as DocKey[]) {
				if (drafts[key] === saved[key]) drafts[key] = docs[key];
			}
			drafts = { ...drafts };
			saved = docs;
		} catch (error) {
			workspaceError = error instanceof Error ? error.message : 'Could not load this agent’s workspace.';
		} finally {
			workspaceLoading = false;
		}
	}

	async function loadRow() {
		legacyToken = 'loading';
		confirmRemoval = false;
		try {
			const row = await getAgentRow(agent.id);
			legacyToken = row.id !== agent.id ? 'error' : row.has_discord_token ? 'stored' : 'empty';
		} catch {
			legacyToken = 'error';
		}
	}

	async function loadMcp() {
		mcpLoading = true;
		mcpError = null;
		try {
			const [serverList, grantList] = await Promise.all([listMCPServers(), listMCPGrants(agent.id)]);
			servers = serverList.servers ?? [];
			grants = grantList.grants ?? [];
			mcpLoaded = true;
		} catch (error) {
			mcpError = error instanceof Error ? error.message : 'Could not load MCP servers.';
		} finally {
			mcpLoading = false;
		}
	}

	async function toggleGrant(server: string, granted: boolean) {
		mcpBusy = server;
		try {
			if (granted) await revokeMCPServer(agent.id, server);
			else await grantMCPServer(agent.id, server);
			await loadMcp();
		} catch (error) {
			addToast(error instanceof Error ? error.message : 'Could not change the grant.', 'error');
		} finally {
			mcpBusy = null;
		}
	}

	async function saveDoc() {
		const key = docKey;
		const submitted = drafts[key];
		const file = activeDoc.file;
		docSaving = true;
		try {
			await updateForvenAgentDocument(agent.id, key, submitted);
			saved = { ...saved, [key]: submitted };
			addToast(`${file} saved. The next run reads it.`, 'success');
		} catch (error) {
			addToast(error instanceof Error ? error.message : `Could not save ${file}.`, 'error');
		} finally {
			docSaving = false;
		}
	}

	async function saveName() {
		const name = nameDraft.trim();
		if (!name || name === savedName) return;
		nameSaving = true;
		try {
			await renameAgent(agent.id, name);
			savedName = name;
			addToast(`Renamed to “${name}”.`, 'success');
			dispatch('changed');
		} catch (error) {
			addToast(error instanceof Error ? error.message : 'Could not rename the agent.', 'error');
		} finally {
			nameSaving = false;
		}
	}

	async function removeLegacyToken() {
		if (!confirmRemoval || legacyToken !== 'stored' || discordSaving) return;
		discordSaving = true;
		discordError = '';
		try {
			const updated = await updateForvenAgent(agent.id, { clear_discord_token: true });
			if (updated.id !== agent.id || updated.has_discord_token !== false) {
				throw new Error('Removal could not be verified. Check the agent again.');
			}
			legacyToken = 'empty';
			addToast('Unused agent token removed. The shared bot is unchanged.', 'success');
		} catch (error) {
			discordError = error instanceof Error ? error.message : 'Could not remove the token. Try again.';
			await loadRow();
		} finally {
			confirmRemoval = false;
			discordSaving = false;
		}
	}

	async function testDiscord() {
		discordTesting = true;
		discordError = '';
		try {
			const result = await testForvenAgentDiscord(agent.id);
			addToast(`Test message sent to #${result.channel}.`, 'success');
		} catch (error) {
			discordError = error instanceof Error ? error.message : 'Check the shared bot settings and try again.';
		} finally {
			discordTesting = false;
		}
	}

	async function deleteAgent() {
		// forven.agents.manager.delete_agent removes the agent's runs with it.
		if (!confirm(`Delete ${agent.name}? Its runs and their history are deleted with it. Its memory and documents stay on disk.`)) return;
		deleting = true;
		try {
			await deleteForvenAgent(agent.id);
			addToast(`${agent.name} deleted.`, 'success');
			dispatch('changed');
			dispatch('close');
		} catch (error) {
			addToast(error instanceof Error ? error.message : 'Could not delete the agent.', 'error');
		} finally {
			deleting = false;
		}
	}

	function requestClose() {
		dispatch('close');
	}

	beforeNavigate(({ to, cancel, willUnload }) => {
		if (!dirtyDocs.length && nameDraft.trim() === savedName) return;
		if (to?.url.pathname === '/agents' && !to.url.searchParams.get('tab') && to.url.searchParams.get('agent') === agent.id) return;
		if (willUnload || !confirm('Discard unsaved changes to this agent?')) cancel();
	});

	function onKey(event: KeyboardEvent) {
		// A confirmation above the drawer owns Escape and Tab while it is open.
		const activeDialog = document.activeElement?.closest('[role="dialog"], dialog');
		if (event.defaultPrevented || !drawer || (activeDialog && activeDialog !== drawer)) return;
		if (event.key === 'Escape') requestClose();
		if (event.key !== 'Tab') return;
		const controls = drawer.querySelectorAll<HTMLElement>(
			'a[href], button:enabled, input:enabled, textarea:enabled, select:enabled, summary'
		);
		const visible = Array.from(controls).filter(item => item.getClientRects().length);
		const first = visible[0];
		const last = visible[visible.length - 1];
		if (event.shiftKey && document.activeElement === first) {
			event.preventDefault();
			last.focus();
		} else if (!event.shiftKey && document.activeElement === last) {
			event.preventDefault();
			first.focus();
		}
	}

	function runStatusTone(status: string): keyof typeof TONE_TEXT {
		const value = status.toLowerCase();
		if (value === 'done' || value === 'completed' || value === 'reviewed') return 'ok';
		if (value === 'failed' || value === 'error') return 'fail';
		if (value === 'blocked') return 'caution';
		if (value === 'running') return 'info';
		if (value === 'pending' || value === 'paused_manual') return 'wait';
		return 'idle';
	}

	function runSeconds(start: string | null, end: string | null): number | null {
		const a = parseUtc(start);
		const b = parseUtc(end);
		return a !== null && b !== null && b >= a ? (b - a) / 1000 : null;
	}

	function logTone(level: string): string {
		const value = level.toLowerCase();
		if (value === 'error' || value === 'critical') return 'text-[#f2956f]';
		if (value === 'warning' || value === 'warn') return 'text-[#e7b24a]';
		return 'text-sc-ink2';
	}

	onMount(() => {
		const opener = document.activeElement;
		void loadWorkspace();
		void loadRow();
		closeButton?.focus({ preventScroll: true });
		return () => {
			void tick().then(() => {
				if (opener instanceof HTMLElement && opener.isConnected && document.activeElement === document.body) {
					opener.focus({ preventScroll: true });
				}
			});
		};
	});
</script>

<svelte:window on:keydown={onKey} />

<div class="profile-overlay fixed inset-0 z-[49] flex justify-end" role="presentation" on:click={(event) => { if (event.target === event.currentTarget) requestClose(); }}>
	<div
		bind:this={drawer}
		class="profile flex h-full w-full max-w-[820px] flex-col"
		style:--identity={agentIdentity(agent.id).color}
		role="dialog"
		aria-modal="true"
		aria-label={`${agent.name} details`}
		data-testid="agent-drawer"
	>
		<header class="profile-header max-h-[50dvh] shrink-0 overflow-y-auto">
			<div class="profile-top flex items-start justify-between gap-3">
				<div class="identity flex min-w-0 items-center gap-3">
					<AgentAvatar id={agent.id} size={48} />
					<div class="min-w-0">
						<div class="flex flex-wrap items-center gap-x-3 gap-y-1">
							<h2>{agent.name}</h2>
							<span class="status" class:working={agent.state === 'running'} class:queued={agent.state === 'queued'}>
								<i aria-hidden="true"></i>{meta.label}
							</span>
						</div>
						<div class="identity-meta flex min-w-0 flex-wrap items-center gap-x-2">
							<span>{job.job}</span><span class="separator" aria-hidden="true">/</span><span>{agent.id}</span>
						</div>
					</div>
				</div>
				<div class="actions flex shrink-0 items-center gap-2">
					<button type="button" disabled={workspaceLoading} aria-label={workspaceLoading ? 'Loading…' : 'Reload'}
						title="Reload memory, documents and runs" on:click={() => void loadWorkspace()}>
						<AgentIcon name="refresh" />
						<span class="reload-label">{workspaceLoading ? 'Loading…' : 'Reload'}</span>
					</button>
					{#if canPause(agent)}
						<button type="button" class:resume={!agent.enabled} disabled={toggleBusy}
							title={agent.enabled ? job.pauseEffect : 'Let this agent take runs again'}
							on:click={() => dispatch('toggle', agent)}>
							{toggleBusy ? 'Working…' : agent.enabled ? 'Pause' : 'Resume'}
						</button>
					{/if}
					<button bind:this={closeButton} type="button" aria-label="Close" title="Close agent" on:click={requestClose}>
						<AgentIcon name="close" size={18} />
					</button>
				</div>
			</div>
			<div class="profile-model flex items-center gap-2">
				<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
					<path d="m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10"/>
				</svg>
				<span class="min-w-0 truncate" title={`${model.model} · ${model.provider}`}>{model.model} <span>· {model.provider}</span></span>
			</div>
			<nav class="profile-nav" aria-label="Agent sections">
				{#each TABS as item (item.id)}
					<button
						type="button"
						aria-current={tab === item.id ? 'page' : undefined}
						class:edited={(item.id === 'instructions' && dirtyDocs.length > 0) || (item.id === 'settings' && nameDraft.trim() !== savedName)}
						class:live-active={item.id === 'live' && agent.state === 'running'}
						on:click={() => selectTab(item.id)}
					>
						<svg width="15" height="15" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
							<path d={item.path} />
						</svg>
						{item.label}
					</button>
				{/each}
			</nav>
		</header>

		<div class="profile-content min-h-0 flex-1 overflow-y-auto" bind:this={pane}>
			{#if tab === 'overview'}
				<div class="grid gap-3.5">
					<section class="profile-card current">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h3 class="profile-heading">Current activity</h3>
							<div class="flex items-center gap-3">
								{#if agent.state === 'running'}
									<button type="button" class="profile-link" on:click={() => selectTab('live')}>Watch live <AgentIcon name="chevron" size={14} /></button>
								{/if}
								{#if agent.id === 'brain'}
									<a class="profile-link" href="/brain">Open Brain <AgentIcon name="chevron" size={14} /></a>
								{:else}
									<button type="button" class="profile-link" on:click={() => selectTab('runs')}>View runs <AgentIcon name="chevron" size={14} /></button>
								{/if}
							</div>
						</div>
						<p class="mt-2">{stateLine(agent, now)}</p>
						{#if agent.role}<p class="mt-1 text-[13px] text-[#a4b5cc]">{agent.role}</p>{/if}
						{#if agent.id === 'brain'}
							<div class="mode mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-[#253146] pt-3">
								{#if autonomy}
									<span class="flex items-center gap-1.5"><AgentIcon name="brief" size={15} />
										{autonomy === 'auto' ? 'Full Auto' : autonomy === 'semi_auto' ? 'Semi' : autonomy.charAt(0).toUpperCase() + autonomy.slice(1)}
									</span>
								{/if}
								<p>The mode in the top bar controls automatic Brain cycles.</p>
							</div>
						{/if}
					</section>
					<dl class="profile-stats">
						{#each [
							[`Runs · ${window}`, stats.runs.toLocaleString('en-US'), `${stats.ok} done · ${stats.blocked} blocked · ${stats.failed} failed`],
							['Success rate', fmtRate(stats.success_rate), 'Excludes cancelled runs'],
							['Median run', fmtSeconds(stats.median_seconds), 'Successful runs'],
							['Spend · ' + window, fmtSpend(agent.spend.details?.window, agent.spend.window), `${fmtSpend(agent.spend.details?.d30, agent.spend.d30)} over 30 days`],
						] as [label, value, sub] (label)}
							<div>
								<dt>{label}</dt>
								<dd class:verbose={value.length > 10}>{value}</dd>
								<dd>{sub}</dd>
							</div>
						{/each}
					</dl>
					<section class="profile-card">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h3 class="profile-heading">Runs over {windowWords}</h3>
							<span class="text-[13px] text-[#a4b5cc]">{fmtTokens(stats.tokens)} tokens</span>
						</div>
						{#if stats.buckets.some(b => b.ok || b.blocked || b.failed)}
							<div class="chart" bind:clientWidth={chartWidth}>
								<Sparkbars buckets={stats.buckets} height={76} barWidth={Math.max(1, (chartWidth + 3) / stats.buckets.length - 3)} gap={3}
									label={`${stats.ok} done, ${stats.blocked} blocked and ${stats.failed} failed over ${windowWords}`} />
							</div>
							<div class="mt-1.5 flex justify-between text-xs text-[#a4b5cc]">
								<span>{window === '7d' ? '7 days ago' : '24 hours ago'}</span><span>Now</span>
							</div>
							<div class="legend mt-2 flex flex-wrap items-center gap-x-4 gap-y-2">
								<span style="--key:#3cc48f">Done</span><span style="--key:#e7b24a">Blocked</span><span style="--key:#e5574f">Failed</span>
								{#if stats.stopped}<span>{stats.stopped} cancelled</span>{/if}
							</div>
						{:else}
							<p class="profile-message">No completed, blocked or failed runs in this period.</p>
						{/if}
						{#if types.length > 0}
							<div class="types mt-3 flex flex-wrap gap-2 border-t border-[#253146] pt-3">
								{#each types as [type, count] (type)}
									<span>{count.toLocaleString('en-US')} {typeLabel(type, count)}</span>
								{/each}
							</div>
						{/if}
					</section>
					{#if attention.length > 0}
						<div class="max-h-[340px] overflow-auto">
							<NeedsYouPanel items={attention} busy={attentionBusy} on:action={(event) => dispatch('action', event.detail)} />
						</div>
					{/if}
					{#if agent.last}
						<section class="profile-card">
							<div class="flex flex-wrap items-center justify-between gap-2">
								<h3 class="profile-heading">Last finished {agent.id === 'brain' ? 'cycle' : 'run'}</h3>
								<span class="text-xs text-[#a4b5cc]" title={shortDateTime(agent.last.completed_at)}>{ago(agent.last.completed_at, now)}</span>
							</div>
							<p class="mt-2 text-[13px] text-[#c5d4e9]"><span class={TONE_TEXT[runStatusTone(agent.last.status)]}>{agent.last.status}</span> · {agent.last.title}</p>
							{#if agent.last.error}<p class="mt-2 break-words text-[13px] text-[#f8a48a]">{agent.last.error}</p>{/if}
						</section>
					{/if}
				</div>
			{:else if tab === 'live'}
				<AgentLiveFeed {agent} {workspace} {now} />
			{:else if tab === 'runs'}
				<section class="profile-card">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<h3 class="profile-heading">Recent runs</h3>
						<a class="profile-link" href={`/agents?tab=tasks&agent=${encodeURIComponent(agent.id)}`}>All runs <AgentIcon name="chevron" size={14} /></a>
					</div>
					{#if agent.id === 'brain'}
						<p class="mt-2 text-[13px] text-[#a4b5cc]">Find scheduled cycles on the <a class="profile-link" href="/brain">Brain page</a>.</p>
					{/if}
					{#if workspaceError}
						<p class="profile-message" role="alert">{workspaceError}</p>
					{:else if !workspace}
						<p class="profile-message" aria-busy="true">Loading runs…</p>
					{:else if !workspace.runs?.length}
						<p class="profile-message">No runs yet.</p>
					{:else}
						<p class="mt-2 text-[13px] text-[#a4b5cc]">Showing the latest {plural(workspace.runs.length, 'run')}. Open a run for its full transcript.</p>
						<ol class="run-list mt-4">
							{#each workspace.runs as run (run.id)}
								{@const seconds = runSeconds(run.started_at, run.completed_at)}
								{@const timestamp = run.completed_at ?? run.started_at ?? run.created_at}
								<li>
									<a href={taskHref(run, '/agents')}>
										<span class="min-w-0 grow">
											<strong class="block font-medium">{run.title || typeLabel(run.type)}</strong>
											<span class="run-meta">
												<span class={TONE_TEXT[runStatusTone(run.status)]}>{run.status}</span> · {typeLabel(run.type)}{seconds !== null ? ` · ${fmtSeconds(seconds)}` : ''}{run.total_tokens ? ` · ${fmtTokens(run.total_tokens)} tokens` : ''}{run.spend_details || run.cost_usd != null ? ` · ${fmtSpend(run.spend_details, run.cost_usd)}` : ''}{run.model_id ? ` · ${run.model_id}` : ''}
											</span>
											{#if run.error}<span class="mt-1 block truncate text-[13px] text-[#f8a48a]" title={run.error}>{run.error}</span>{/if}
										</span>
										<time datetime={timestamp ?? undefined} title={shortDateTime(timestamp)}>{ago(timestamp, now)}</time>
										<AgentIcon name="chevron" size={15} />
									</a>
								</li>
							{/each}
						</ol>
					{/if}
				</section>
			{:else if tab === 'memory'}
				<div class="grid min-w-0 gap-3.5 text-[13px] leading-relaxed text-[#a4b5cc] [overflow-wrap:anywhere]">
					<section class="profile-card grid min-w-0 gap-3.5">
						<div>
							<div class="flex flex-wrap items-center justify-between gap-2">
								<h3 class="profile-heading">Long-term memory</h3>
								<span class="rounded-md bg-[#8dbfff12] px-2 py-1 text-[11px] font-medium text-[#8dbfff]">Read only</span>
							</div>
							<p class="m-0 mt-1">The agent saves lessons here and reads them at the start of each run.</p>
						</div>
						{#if workspaceError}
							<p class="m-0 text-[#ffb876]" role="status">{workspaceError}</p>
						{:else if !workspace}
							<p class="m-0" role="status">Loading memory…</p>
						{:else}
							<div class="min-w-0 overflow-hidden rounded-[10px] border border-[#253146] bg-[#0b1320]">
								<div class="flex items-center gap-2 border-b border-[#253146] bg-[#152136] px-3.5 py-2.5 text-[11px]">
									<svg class="shrink-0 text-[#8dbfff]" aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.7" fill="none" stroke-linejoin="round" stroke-linecap="round">
										<path d="M4 5a2 2 0 0 1 2-2h14v15H6a2 2 0 0 0 0 4h14M4 5v15M9 8h6M9 12h4" />
									</svg>
									<code class="font-plex-mono">agents/{agent.id}/memory/<span class="text-[#e9f1fe]">MEMORY.md</span></code>
								</div>
								{#if workspace.memory?.trim()}
									<pre class="m-0 max-h-[52vh] overflow-auto whitespace-pre-wrap p-3.5 font-plex-mono text-[12px] leading-[1.7] text-[#c7d4e6]">{workspace.memory}</pre>
								{:else}
									<p class="m-0 px-3 py-7 text-center">This agent has not written any long-term memory yet.</p>
								{/if}
							</div>
						{/if}
					</section>
					{#if workspace && !workspaceError}
						<section class="profile-card grid min-w-0 gap-3.5">
							<h3 class="profile-heading">Logs</h3>
							<div class="divide-y divide-[#253146] border-t border-[#253146]">
								<details>
									<summary class="cursor-pointer py-3 text-[#a4b5cc] marker:text-[#8dbfff] hover:text-[#e9f1fe]">
										<span class="ml-1 font-medium text-[#e9f1fe]">Today’s log</span> · {workspace.memory_day}{workspace.memory_today?.trim() ? '' : ' (empty)'}
									</summary>
									{#if workspace.memory_today?.trim()}
										<pre class="m-0 mb-3 max-h-[40vh] overflow-auto whitespace-pre-wrap rounded-[10px] bg-[#0b1320] p-3.5 font-plex-mono text-[12px] leading-[1.7] text-[#c7d4e6]">{workspace.memory_today}</pre>
									{:else}
										<p class="m-0 mb-3 text-xs">No notes today.</p>
									{/if}
								</details>
								<details>
									<summary class="cursor-pointer pt-3 marker:text-[#8dbfff] hover:text-[#e9f1fe]">
										<span class="ml-1 font-medium text-[#e9f1fe]">Activity log</span> · latest {workspace.logs?.length ?? 0}
									</summary>
									<ol class="m-0 mt-3 max-h-[40vh] list-none divide-y divide-[#253146] overflow-auto rounded-[10px] bg-[#0b1320] px-3.5 py-0 font-plex-mono text-[11.5px]">
										{#each workspace.logs ?? [] as log (log.id)}
											<li class="grid gap-1 py-2.5 sm:grid-cols-[100px_minmax(0,1fr)] sm:gap-3">
												<time datetime={log.created_at} title={shortDateTime(log.created_at)}>{shortDateTime(log.created_at)}</time>
												<span class={logTone(log.level)}>{log.message}</span>
											</li>
										{:else}
											<li class="py-3">No log lines yet.</li>
										{/each}
									</ol>
								</details>
							</div>
						</section>
					{/if}
				</div>
			{:else if tab === 'instructions'}
				<section class="profile-card grid min-w-0 gap-3.5 text-[13px] leading-relaxed text-[#a4b5cc]">
					<div>
						<h3 class="profile-heading">Workspace instructions</h3>
						<p class="m-0 mt-1">The agent reads these documents before each task. Saved changes apply to the next run.</p>
					</div>
					<div class="grid grid-cols-3 gap-1 rounded-xl border border-[#253146] bg-[#080e18] p-1" role="tablist" aria-label="Documents">
						{#each DOCS as doc (doc.key)}
							<button
								type="button"
								role="tab"
								id={'doc-' + doc.key}
								aria-selected={docKey === doc.key}
								aria-controls="agent-document"
								class={`rounded-lg border px-1.5 py-2 text-left transition-colors sm:px-3 ${docKey === doc.key ? 'border-[#375073] bg-[#21314a] text-[#e9f1fe]' : 'border-transparent hover:bg-[#152136] hover:text-[#e9f1fe]'}`}
								on:click={() => (docKey = doc.key)}
							>
								<span class="block text-xs font-medium sm:text-[13px]">{doc.label}{#if drafts[doc.key] !== saved[doc.key]}<span class="ml-1 text-[#ffbc73]" aria-hidden="true">●</span><span class="sr-only">Unsaved</span>{/if}</span>
								<span class="mt-0.5 block font-plex-mono text-[10.5px] text-[#a4b5cc]">{doc.file}</span>
							</button>
						{/each}
					</div>
					<div id="agent-document" class="grid min-w-0 gap-3.5" role="tabpanel" aria-labelledby={'doc-' + docKey}>
						{#if workspaceError}
							<p class="m-0 text-[#ffb876]" role="status">{workspaceError}</p>
						{:else if !workspace}
							<p class="m-0" role="status">Loading documents…</p>
						{:else}
							<p class="m-0 text-xs leading-relaxed" id="agent-document-help">
								{activeDoc.help}
								{#if !saved[docKey].trim()} The saved file is empty, so the agent uses its built-in instructions.{/if}
							</p>
							<textarea
								class="min-h-[40dvh] w-full resize-y rounded-[10px] border border-[#314058] bg-[#0b1320] p-3.5 font-plex-mono text-[12px] leading-[1.7] text-[#e9f1fe] outline-none transition-colors focus:border-[#8dbfff] focus:ring-2 focus:ring-[#8dbfff1c]"
								spellcheck="false"
								aria-label={activeDoc.file}
								aria-describedby="agent-document-help"
								bind:value={drafts[docKey]}
							></textarea>
							<div class="flex flex-wrap items-center justify-between gap-2">
								<div class="flex flex-wrap items-center gap-x-2 text-xs">
									<span>{drafts[docKey].length.toLocaleString('en-US')} characters</span>
									{#if drafts[docKey] !== saved[docKey]}<span class="text-[#ffbc73]">Unsaved</span>{/if}
								</div>
								<div class="ml-auto flex gap-2">
									<button type="button" class="rounded-[9px] border border-[#314058] px-3 py-2 text-xs font-medium text-[#e9f1fe] enabled:hover:bg-[#1c2a3d] disabled:opacity-40" disabled={drafts[docKey] === saved[docKey] || docSaving} on:click={() => (drafts = { ...drafts, [docKey]: saved[docKey] })}>Revert</button>
									<button type="button" class="rounded-[9px] border border-[#acd2ff] bg-[#92c5ff] px-3 py-2 text-xs font-semibold text-[#07182c] enabled:hover:bg-[#b4d8ff] disabled:opacity-40" disabled={drafts[docKey] === saved[docKey] || docSaving} on:click={saveDoc}>{docSaving ? 'Saving…' : `Save ${activeDoc.file}`}</button>
								</div>
							</div>
						{/if}
					</div>
				</section>
			{:else if tab === 'tools'}
				<div class="grid min-w-0 gap-3.5 text-[13px] leading-relaxed text-[#a4b5cc] [overflow-wrap:anywhere]">
					<section class="profile-card grid min-w-0 gap-3.5">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h3 class="profile-heading">Built-in tools</h3>
							<a class="text-xs font-medium text-[#8dbfff] hover:underline" href={`/agents/toolsets?agent=${encodeURIComponent(agent.id)}`}>See what it can use →</a>
						</div>
						<p class="m-0">Review which tools {agent.name} can use for strategy development, research, routine tasks and direct requests.</p>
					</section>
					<section class="profile-card grid min-w-0 gap-3.5">
						<div>
							<div class="flex flex-wrap items-center justify-between gap-2">
								<h3 class="profile-heading">MCP servers</h3>
								{#if mcpLoaded && !mcpError && servers.length}
									<span class="rounded-md bg-[#8dbfff12] px-2 py-1 text-[11px] font-medium text-[#8dbfff]">
										{servers.filter(server => grantedNames.has(server.name)).length} of {servers.length} granted
									</span>
								{/if}
							</div>
							<p class="m-0 mt-1">The agent needs a grant to call tools from an enabled server.</p>
						</div>
						{#if mcpError}
							<p class="m-0 text-[#ffb876]" role="status">{mcpError}</p>
						{:else if mcpLoading && !mcpLoaded}
							<p class="m-0" role="status">Loading servers…</p>
						{:else if servers.length === 0}
							<p class="m-0 rounded-[10px] border border-[#253146] bg-[#0b1320] px-3.5 py-5 text-center">
								No MCP servers are configured. Add one under <a class="font-medium text-[#8dbfff] hover:underline" href="/integrations/mcp">Integrations → MCP</a>.
							</p>
						{:else}
							<ul class="m-0 list-none divide-y divide-[#253146] border-t border-[#253146] p-0">
								{#each servers as server (server.name)}
									{@const granted = grantedNames.has(server.name)}
									<li class="flex flex-wrap items-center justify-between gap-3 py-3 last:pb-0">
										<div class="min-w-0 flex-1 basis-40">
											<div class="flex items-center gap-2 font-medium text-[#e9f1fe]">
												<span aria-hidden="true" class={`h-1.5 w-1.5 shrink-0 rounded-full ${server.enabled ? 'bg-[#56dfbe]' : 'bg-[#8396b2]'}`}></span>
												{server.name}
											</div>
											<div class="mt-1 text-xs">{server.transport} · {server.enabled ? 'Enabled' : 'Disabled · Enable in Integrations to register tools'}{#if server.enabled && server.registered_tool_count != null} · {plural(server.registered_tool_count, 'tool')}{/if}</div>
										</div>
										<button
											type="button"
											class={`rounded-[9px] border px-3 py-2 text-xs font-medium transition-colors disabled:opacity-50 ${granted ? 'border-[#56dfbe40] bg-[#56dfbe0d] text-[#56dfbe] hover:border-[#ff8caa80] hover:text-[#ff8caa]' : 'border-[#314058] bg-[#152136] text-[#8dbfff] hover:bg-[#1c2a3d]'}`}
											disabled={mcpBusy !== null}
											on:click={() => toggleGrant(server.name, granted)}
										>{mcpBusy === server.name ? 'Working…' : granted ? 'Granted · revoke' : 'Grant'}</button>
									</li>
								{/each}
							</ul>
						{/if}
					</section>
				</div>
			{:else if tab === 'settings'}
				{@const chain = failover?.chains['agent:' + agent.id] ?? []}
				{@const primary = String(agent.model ?? '').trim().toLowerCase()}
				{@const assigned = [primary, ...chain.map(providerOf)]}
				{@const backup = failover?.backup && !assigned.includes(providerOf(failover.backup)) ? failover.backup : ''}
				{@const routes = backup ? [...chain, backup] : chain}
				{@const providers = backup ? [...assigned, providerOf(backup)] : assigned}
				{@const disconnected = failover ? [...new Set(providers.filter(id => id && !failover?.connected.has(id)))] : []}
				<div class="grid min-w-0 gap-3.5 text-[13px] text-[#a4b5cc]">
					<section class="profile-card">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h3 class="profile-heading">Model routing</h3>
							<a class="text-[12px] font-medium text-[#8dbfff] hover:underline" href="/agents?tab=routing">Edit models & fallbacks →</a>
						</div>
						<dl class="mt-3 min-w-0 divide-y divide-[#253146] rounded-[10px] border border-[#253146] bg-[#0c1420] text-[12px]">
							<div class="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1 px-3 py-2.5">
								<dt class="w-[76px] text-[#8dbfff]">Primary</dt>
								<dd class="flex min-w-0 flex-1 basis-36 flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 [overflow-wrap:anywhere]">
									<strong class="min-w-0 text-[13px] font-semibold text-[#e9f1fe]">{model.model}</strong>
									<span>{model.provider}</span>
								</dd>
							</div>
							{#each routes as key, i}
								<div class="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1 px-3 py-2">
									<dt class="w-[76px]">{i === chain.length ? 'Backup' : 'Fallback ' + (i + 1)}</dt>
									<dd class="flex min-w-0 flex-1 basis-36 flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 [overflow-wrap:anywhere]">
										<span class="min-w-0 text-[#c9d7eb]">{modelOf(key)}</span>
										<span>{providerLabel(providerOf(key))}</span>
									</dd>
								</div>
							{:else}
								<div class="flex flex-wrap gap-x-3 gap-y-1 px-3 py-2">
									<dt class="w-[76px]">Fallbacks</dt>
									<dd>{failover ? 'None configured' : 'Unavailable'}</dd>
								</div>
							{/each}
						</dl>
						{#if disconnected.length}
							<div class="mt-2.5 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 text-[12px]">
								<span class="min-w-0 [overflow-wrap:anywhere]" title={fallback?.help}>Not connected · {disconnected.map(providerLabel).join(', ')}</span>
								<a href="/agents?tab=providers" class="font-medium text-[#8dbfff] hover:underline">Manage providers →</a>
							</div>
						{:else if fallback && routes.length}
							<p class="mt-2 text-[12px]" title={fallback.help}>
								{fallback.covered ? fallback.help : 'All models use ' + model.provider + '.'}
							</p>
						{/if}
					</section>

					<section class="profile-card">
						<label class="profile-heading" for="agent-name">Display name</label>
						<div class="mt-2.5 flex min-w-0 gap-2">
							<input id="agent-name" class="h-9 min-w-0 flex-1 rounded-lg border border-[#2b3b53] bg-[#0c1420] px-3 text-[13px] text-[#e9f1fe] focus:border-[#8dbfff]" maxlength="60" bind:value={nameDraft} />
							<button type="button" class="rounded-lg border border-[#a6d1ff] bg-[#92c5ff] px-3.5 text-[12px] font-semibold text-[#07182c] hover:bg-[#b4d8ff] disabled:border-[#2b3b53] disabled:bg-[#182437] disabled:text-[#889cb9]" disabled={nameSaving || !nameDraft.trim() || nameDraft.trim() === savedName} on:click={saveName}>{nameSaving ? 'Saving…' : 'Rename'}</button>
						</div>
					</section>

					{#if canPause(agent)}
						<section class="profile-card">
							<div class="flex flex-wrap items-center justify-between gap-2">
								<h3 class="profile-heading flex items-center gap-2">
									<span aria-hidden="true" class={agent.enabled ? 'h-1.5 w-1.5 rounded-full bg-[#56dfbe]' : 'h-1.5 w-1.5 rounded-full bg-[#8d9bb1]'}></span>
									{agent.enabled ? 'Taking runs' : 'Paused'}
								</h3>
								<button type="button" class="rounded-lg border border-[#344760] bg-[#182437] px-3 py-1.5 text-[12px] font-medium text-[#d7e5f8] hover:border-[#516581] hover:text-white disabled:opacity-50" disabled={toggleBusy} on:click={() => dispatch('toggle', agent)}>{agent.enabled ? 'Pause agent' : 'Resume agent'}</button>
							</div>
							<p class="mt-2 text-[12px]">{job.pauseEffect} A run already in progress finishes.</p>
						</section>
					{/if}

					<section class="profile-card grid min-w-0 gap-2.5" data-testid="agent-discord">
						<div class="flex flex-wrap items-center justify-between gap-2">
							<h3 class="profile-heading">Discord messages</h3>
							<a class="text-[12px] font-medium text-[#8dbfff] hover:underline" href="/settings#notifications">Configure Discord →</a>
						</div>
						<div class="flex flex-wrap items-center justify-between gap-3 text-[12px]">
							<p class="min-w-0 flex-1 basis-48">The shared Discord bot posts one test message to this agent’s channel.</p>
							<button type="button" class="rounded-lg border border-[#344760] bg-[#182437] px-3 py-1.5 font-medium text-[#d7e5f8] hover:border-[#516581] hover:text-white disabled:opacity-40" disabled={discordTesting || discordSaving} on:click={testDiscord}>{discordTesting ? 'Sending…' : 'Send channel test'}</button>
						</div>
						{#if discordError}
							<p class="text-[12px] text-[#ffad9f] [overflow-wrap:anywhere]" role="alert">{discordError}</p>
						{/if}
						{#if legacyToken === 'loading'}
							<p class="text-[12px]">Checking for an unused token…</p>
						{:else if legacyToken === 'error'}
							<p class="text-[12px]" role="alert">Could not check for an unused token. <button type="button" class="text-[#8dbfff] underline" on:click={loadRow}>Retry check</button></p>
						{:else if legacyToken === 'stored'}
							<div class="flex flex-wrap items-center gap-2 border-t border-[#253146] pt-3 text-[12px]">
								{#if confirmRemoval}
									<p class="w-full text-[#e9f1fe]">Permanently remove this agent’s unused token? The shared bot and older backups will stay unchanged.</p>
									<button class="rounded-lg border border-[#344760] px-3 py-1.5 text-[#d7e5f8] hover:text-white disabled:opacity-50" type="button" disabled={discordSaving} on:click={() => (confirmRemoval = false)}>Keep token</button>
									<button class="rounded-lg border border-[#ff8c8c]/40 px-3 py-1.5 text-[#ffad9f] hover:bg-[#ff8c8c]/10 disabled:opacity-50" type="button" disabled={discordSaving || discordTesting} on:click={removeLegacyToken}>{discordSaving ? 'Removing…' : 'Confirm removal'}</button>
								{:else}
									<p>An older version saved a separate token here. Revoke it in Discord if no other service uses it.</p>
									<button class="rounded-lg border border-[#344760] px-3 py-1.5 text-[#d7e5f8] hover:text-white" type="button" on:click={() => (confirmRemoval = true)}>Remove unused token</button>
								{/if}
							</div>
						{/if}
					</section>
					{#if !agent.is_core}
						<section class="profile-card flex flex-wrap items-center justify-between gap-3">
							<div class="min-w-0 flex-1 basis-48">
								<h3 class="profile-heading">Delete this agent</h3>
								<p class="mt-1 text-[12px]">Deletes its run history and keeps its memory and documents on disk.</p>
							</div>
							<button type="button" class="rounded-lg border border-[#ff8c8c]/40 px-3 py-1.5 text-[12px] font-medium text-[#ffad9f] hover:bg-[#ff8c8c]/10 disabled:opacity-50" disabled={deleting} on:click={deleteAgent}>{deleting ? 'Deleting…' : 'Delete agent'}</button>
						</section>
					{/if}
				</div>
			{/if}
		</div>

	</div>
</div>

<style>
	:global(main:has(.profile-overlay)) { z-index: 60; }
	.profile-overlay { background: #030812a8; backdrop-filter: blur(4px); }
	.profile {
		--inset: 22px;
		--edge: #253146;
		--muted: #a4b5cc;
		--link: #8dbfff;
		background: #0a111c;
		border-left: 1px solid var(--edge);
		color: #e9f1fe;
		font-size: 14px;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
		box-shadow: -18px 0 55px #02071259;
	}
	.profile :is(button, a, summary):focus-visible { outline: 2px solid var(--link); outline-offset: 2px; }
	.profile-header {
		padding: var(--inset) var(--inset) 0;
		background: radial-gradient(ellipse at top left, color-mix(in srgb, var(--identity) 15%, transparent), transparent 65%), #101a29;
		border-bottom: 1px solid var(--edge);
	}
	.profile-top h2 { margin: 0; font-size: 23px; line-height: 1.22; font-weight: 600; letter-spacing: -.55px; }
	.identity-meta { color: var(--muted); font-size: 13px; margin-top: 3px; }
	.separator { color: #687f99; }
	.status {
		color: #bbccdf;
		display: inline-flex;
		align-items: center;
		gap: 6px;
		background: color-mix(in srgb, currentColor 9%, transparent);
		padding: 3px 8px;
		font-size: 12px;
		font-weight: 500;
		border-radius: 7px;
	}
	.status i, .legend span::before, .edited::after {
		display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: currentColor;
	}
	.status.working { color: #56dfbe; }
	.status.working i { box-shadow: 0 0 7px currentColor; }
	.status.queued { color: var(--link); }
	.profile-model { margin: 13px 0 3px; color: #cfdef2; font-size: 13px; }
	.profile-model svg { color: var(--identity); flex-shrink: 0; }
	.profile-model span span { color: var(--muted); }
	.actions button {
		display: flex;
		justify-content: center;
		align-items: center;
		gap: 6px;
		font-size: 13px;
		font-weight: 500;
		height: 34px;
		padding: 0 11px;
		color: #c9d7eb;
		background: #162236;
		border: 1px solid #2b3b53;
		border-radius: 9px;
	}
	.actions button:last-child { width: 34px; padding: 0; }
	.actions button.resume { color: var(--link); }
	.actions button:disabled { opacity: .5; }
	.actions button:enabled:hover { background: #21304a; border-color: #506481; color: white; }
	.profile-nav { display: flex; gap: 20px; margin-top: 6px; overflow-x: auto; }
	.profile-nav button {
		display: flex; align-items: center; justify-content: center; gap: 7px; position: relative;
		white-space: nowrap; padding: 12px 0; color: var(--muted); border-bottom: 2px solid transparent;
		font-size: 13px; font-weight: 550;
	}
	.profile-nav button:hover { color: white; }
	.profile-nav button[aria-current] { border-color: var(--link); color: var(--link); }
	.profile-nav .edited::after { position: absolute; top: 9px; right: -7px; content: ''; color: #ffbd70; }
	.profile-nav .live-active::after {
		position: absolute; top: 9px; right: -8px; content: '';
		display: inline-block; width: 6px; height: 6px; border-radius: 50%;
		background: #56dfbe; box-shadow: 0 0 7px #56dfbe;
	}
	.profile-content { padding: var(--inset); overscroll-behavior: contain; }
	.profile-card, .profile-stats {
		min-width: 0;
		background: #101a29;
		border: 1px solid var(--edge);
		border-radius: 14px;
		padding: 16px;
	}
	.profile-heading { margin: 0; color: #e9f1fe; font-size: 16px; line-height: 1.35; letter-spacing: -.3px; font-weight: 600; }
	.profile-link { display: inline-flex; align-items: center; gap: 4px; font-weight: 500; font-size: 13px; color: var(--link); }
	.profile-link:hover { text-decoration: underline; text-underline-offset: 3px; }
	.profile-message { color: var(--muted); padding: 24px 0 12px; text-align: center; font-size: 13px; }
	.profile-message[role=alert] { color: #ffad9f; }
	.mode { color: var(--muted); font-size: 13px; }
	.mode span { font-weight: 500; color: var(--link); }
	.profile-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 1px; background: var(--edge); padding: 0; overflow: hidden; }
	.profile-stats > div { padding: 14px; background: #101a29; }
	.profile-stats dt { color: #c5d4e9; font-size: 13px; }
	.profile-stats dd:first-of-type { margin: 6px 0 4px; font-size: 23px; font-weight: 550; line-height: 1.25; letter-spacing: -.5px; }
	.profile-stats dd.verbose { font-size: 15px; font-weight: 500; letter-spacing: 0; }
	.profile-stats dd:last-child { color: var(--muted); font-size: 12px; }
	.chart {
		margin-top: 16px;
		background: repeating-linear-gradient(to bottom, var(--edge) 0 1px, transparent 1px 25px);
	}
	.chart :global(svg) { width: 100%; height: auto; }
	.legend { color: var(--muted); font-size: 12px; }
	.legend span[style]::before { content: ''; background: var(--key); margin-right: 6px; vertical-align: 1px; }
	.types span { font-size: 12px; padding: 3px 8px; background: #1c2a3f; color: #c5d4e9; border-radius: 6px; }
	.run-list li { border-top: 1px solid var(--edge); }
	.run-list a { display: flex; align-items: center; color: var(--muted); padding: 13px 0; gap: 12px; }
	.run-list strong { color: #e9f1fe; }
	.run-list a:hover strong { color: var(--link); }
	.run-list time { white-space: nowrap; font-size: 12px; }
	.run-meta { display: block; margin-top: 4px; font-size: 12px; }
	@media (max-width: 720px) {
		.profile { --inset: 14px; }
		.profile-nav { justify-content: space-between; gap: 10px; }
		.profile-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
		.profile-card, .profile-stats > div { padding: 13px; }
	}
	@media (max-width: 610px) {
		.profile-nav { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0 8px; }
		.profile-nav button { padding: 8px 0; font-size: 12.5px; }
		.profile-top h2 { font-size: 19px; }
		.identity { --agent-avatar-size: 36px; gap: 8px; }
		.identity-meta { font-size: 12px; }
		.actions { gap: 5px; }
		.actions button { padding: 0 8px; font-size: 12px; }
		.reload-label { display: none; }
		.profile-model { font-size: 12px; }
	}
	@media (max-width: 420px) {
		.profile-nav svg, .identity-meta .separator, .identity-meta span:last-child { display: none; }
		.profile-top { gap: 6px; }
		.profile-top h2 { font-size: 17px; }
		.status { font-size: 11px; padding: 2px 5px; }
		.run-list a { gap: 6px; }
	}
</style>
