<script lang="ts">
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import {
		deleteAgentToolsetOverrides,
		getAgentToolsets,
		getForvenAgents,
		type AgentToolsetsResponse,
		type ForvenAgent,
		type ToolDefinition,
		type ToolsetOverrideRule,
	} from '$lib/api/forven';

	// The kinds of work an agent does, in the order shown. Each is a tools
	// context in forven.agents.tool_registry; forven.agents.runner picks it from
	// the task type. 'recovery' is not listed: no task runs in it.
	const JOBS: Array<{ context: string; label: string; help: string }> = [
		{ context: 'develop', label: 'Building strategies', help: 'Idea and strategy-building tasks.' },
		{ context: 'research', label: 'Research', help: 'Research and analysis tasks.' },
		{
			context: 'scheduled',
			label: 'Routine work',
			help: 'Everything else Forven runs on its own: backtests, risk checks, post-mortems, Brain cycles.',
		},
		{ context: 'interactive', label: 'When you ask', help: 'Your chat and tasks you start by hand.' },
	];

	type ToolRow = { tool: ToolDefinition; summary: string; jobs: Record<string, boolean>; everywhere: boolean };

	let agents: ForvenAgent[] = [];
	let agentsLoading = true;
	let agentsError: string | null = null;
	let selectedAgentId = '';
	let toolsets: AgentToolsetsResponse | null = null;
	let loading = false;
	let clearing = false;
	let error: string | null = null;
	let actionError: string | null = null;
	let actionMessage: string | null = null;
	let nameFilter = '';
	let selectedContext = '';

	$: rows = toolsets ? buildRows(toolsets) : [];
	$: filteredRows = rows.filter((row) => {
		if (selectedContext && !row.jobs[selectedContext]) return false;
		const needle = nameFilter.trim().toLowerCase();
		return !needle || row.tool.name.toLowerCase().includes(needle) || row.summary.toLowerCase().includes(needle);
	});
	$: savedOverrides = toolsets ? collectOverrides(toolsets) : [];
	$: selectedAgent = agents.find((a) => String(a.id) === selectedAgentId);

	function firstSentence(text: string | undefined): string {
		const clean = String(text || '').trim();
		// A sentence ends at . ! ? before a capital letter or the end, so 'e.g. orb' doesn't.
		const match = clean.match(/^.*?[.!?](?=\s+[A-Z]|$)/);
		return (match ? match[0] : clean).trim();
	}

	function buildRows(data: AgentToolsetsResponse): ToolRow[] {
		const out: ToolRow[] = [];
		for (const tool of data.all_tools) {
			const jobs: Record<string, boolean> = {};
			let available = false;
			for (const job of JOBS) {
				const entry = data.contexts[job.context]?.effective.find((e) => e.name === tool.name);
				// No entry: the tool is outside this agent's permissions.
				if (entry) available = true;
				jobs[job.context] = Boolean(entry?.enabled);
			}
			if (!available) continue;
			out.push({
				tool,
				summary: firstSentence(tool.description),
				jobs,
				everywhere: JOBS.every((job) => jobs[job.context]),
			});
		}
		// Tools usable everywhere first, then the rest; alphabetical within each.
		return out.sort((a, b) =>
			a.everywhere === b.everywhere ? a.tool.name.localeCompare(b.tool.name) : a.everywhere ? -1 : 1,
		);
	}

	function collectOverrides(data: AgentToolsetsResponse): Array<ToolsetOverrideRule & { context: string }> {
		const out: Array<ToolsetOverrideRule & { context: string }> = [];
		for (const [context, value] of Object.entries(data.contexts)) {
			for (const rule of value.overrides) out.push({ ...rule, context });
		}
		return out;
	}

	function jobLabel(context: string): string {
		return JOBS.find((job) => job.context === context)?.label ?? context;
	}

	async function loadAgents() {
		agentsLoading = true;
		agentsError = null;
		try {
			const list = await getForvenAgents();
			agents = (list || []).filter((a) => !!a.id);
			const requested = $page.url.searchParams.get('agent');
			const preselect =
				requested && agents.some((a) => String(a.id) === requested)
					? requested
					: agents.length > 0
						? String(agents[0].id)
						: '';
			if (!selectedAgentId && preselect) {
				selectedAgentId = preselect;
				await loadToolsets(selectedAgentId);
			}
		} catch (err) {
			agentsError = err instanceof Error ? err.message : String(err);
		} finally {
			agentsLoading = false;
		}
	}

	async function loadToolsets(agentId: string) {
		if (!agentId) return;
		loading = true;
		error = null;
		try {
			toolsets = await getAgentToolsets(agentId);
		} catch (err) {
			error = err instanceof Error ? err.message : String(err);
			toolsets = null;
		} finally {
			loading = false;
		}
	}

	async function handleSelectAgent(id: string) {
		if (id === selectedAgentId) return;
		selectedAgentId = id;
		actionError = null;
		actionMessage = null;
		await loadToolsets(id);
	}

	async function clearOverrides() {
		if (!selectedAgentId || loading || clearing || savedOverrides.length === 0) return;
		const agentId = selectedAgentId;
		const contexts = [...new Set(savedOverrides.map((rule) => rule.context))];
		clearing = true;
		actionError = null;
		actionMessage = null;
		try {
			let deleted = 0;
			for (const context of contexts) {
				deleted += (await deleteAgentToolsetOverrides(agentId, context)).deleted;
			}
			actionMessage = `Removed ${deleted} saved exception${deleted === 1 ? '' : 's'}.`;
		} catch (err) {
			actionError = err instanceof Error ? err.message : String(err);
		} finally {
			await loadToolsets(agentId);
			clearing = false;
		}
	}

	onMount(loadAgents);
</script>

<svelte:head><title>What agents can use | Forven</title></svelte:head>

<div class="toolsets" data-testid="agent-toolsets">
	<a class="back" href={selectedAgentId ? `/agents?agent=${encodeURIComponent(selectedAgentId)}` : '/agents'}>← Agents</a>
	<h1>What agents can use</h1>
	<p>Forven applies safety rules to each job. Nothing that runs on its own can wipe your data.</p>

	{#if agentsLoading}
		<div role="status">Loading agents…</div>
	{:else if agentsError}
		<div role="alert">{agentsError} <button type="button" class="back" on:click={loadAgents}>Retry agents</button></div>
	{:else if agents.length === 0}
		<div role="status">No agents.</div>
	{:else}
		<div class="layout">
			<aside>
				<h2>Agents <span>{agents.length}</span></h2>
				{#each agents as agent}
					<button
						type="button"
						disabled={loading || clearing}
						aria-pressed={selectedAgentId === String(agent.id)}
						on:click={() => void handleSelectAgent(String(agent.id))}
					>
						{agent.name || agent.id}
						<small>{agent.id}</small>
					</button>
				{/each}
			</aside>
			<select class="terminal-input" aria-label="Choose agent" value={selectedAgentId} disabled={loading || clearing}
				on:change={e => void handleSelectAgent(e.currentTarget.value)}>
				{#each agents as agent}
					<option value={agent.id}>{agent.name || agent.id}</option>
				{/each}
			</select>
			<section>
				{#if actionError}<div role="alert">Could not remove every exception. {actionError}</div>{/if}
				{#if actionMessage}<div role="status" class="border border-emerald-900 bg-emerald-500/5 text-emerald-400 text-xs px-3 py-2">{actionMessage}</div>{/if}
				{#if !selectedAgentId}
					<div role="status">Select an agent to see its tools.</div>
				{:else if loading}
					<div role="status">Loading tools for {selectedAgent?.name || selectedAgentId}…</div>
				{:else if error}
					<div role="alert">{error} <button type="button" class="back" on:click={() => void loadToolsets(selectedAgentId)}>Retry tools</button></div>
				{:else if !toolsets}
					<div role="status">No tool data.</div>
				{:else}
					<header>
						<h2>{selectedAgent?.name || toolsets.agent_id} <span>{rows.length} tools</span></h2>
						<p>Choose a job to show only the tools available for that work.</p>
						<div class="jobs">
							{#each JOBS as job}
								<button type="button" aria-pressed={selectedContext === job.context}
									on:click={() => selectedContext = job.context === selectedContext ? '' : job.context}>
									{job.label}
									<strong>{rows.filter(row => row.jobs[job.context]).length}</strong>
									<small>{job.help}</small>
								</button>
							{/each}
						</div>
					</header>

					{#if savedOverrides.length > 0}
						<div class="border border-yellow-900 bg-yellow-500/5 px-3 py-2 text-xs text-sc-ink2 space-y-1.5">
							<div class="flex flex-wrap items-center justify-between gap-2">
								<span class="text-yellow-400">This agent has {savedOverrides.length} saved exception{savedOverrides.length === 1 ? '' : 's'} to the standard rules. They still apply.</span>
								<button type="button" class="terminal-button text-[12px] disabled:opacity-40" disabled={clearing} on:click={() => void clearOverrides()}>
									{clearing ? 'Removing...' : 'Remove exceptions'}
								</button>
							</div>
							<ul class="space-y-0.5">
								{#each savedOverrides as rule}
									<li><span class="font-mono">{rule.tool_name}</span>: {rule.enabled ? 'allowed' : 'blocked'} in {jobLabel(rule.context)}</li>
								{/each}
							</ul>
						</div>
					{/if}

					<div class="matrix">
						<div class="filters">
							<input type="search" id="tool-filter" aria-label="Filter tools" bind:value={nameFilter} placeholder="Filter tools..." class="terminal-input" />
							<span aria-live="polite">{filteredRows.length} shown</span>
							{#if nameFilter || selectedContext}
								<button type="button" on:click={() => { nameFilter = ''; selectedContext = ''; }}>Clear filters</button>
							{/if}
						</div>
						{#if filteredRows.length}
							<table aria-label="Tool availability by job">
								<thead>
									<tr>
										<th>Tool</th>
										{#each JOBS as job}
											<th title={job.help}>{job.label}</th>
										{/each}
									</tr>
								</thead>
								<tbody>
									{#each filteredRows as row}
										<tr>
											<td>
												<code>{row.tool.name}</code>
												{#if row.summary}<small>{row.summary}</small>{/if}
											</td>
											{#each JOBS as job}
												<td data-label={job.label}>
													{#if row.jobs[job.context]}
														<span class="yes" aria-label="Can use">✓</span>
													{:else}
														<span aria-label="Can't use">–</span>
													{/if}
												</td>
											{/each}
										</tr>
									{/each}
								</tbody>
							</table>
						{:else}
							<div role="status">{rows.length ? 'No tools match these filters.' : 'No tools available for this agent.'}</div>
						{/if}
					</div>
				{/if}
			</section>
		</div>
	{/if}
</div>

<style>
	.toolsets {
		container: tools / inline-size;
		--line: #253146;
		--muted: #a4b5cc;
		--accent: #8dbfff;
		max-width: 1440px;
		margin: auto;
		padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 36px;
		color: #e9f1fe;
		font-size: 14px;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	.back, .filters button { color: var(--accent); font-size: 13px; }
	.back:hover, .filters button:hover { text-decoration: underline; }
	h1 { font-weight: 600; font-size: 24px; letter-spacing: -.65px; margin-top: 7px; }
	h2 { font-weight: 600; font-size: 17px; }
	h2 span { display: inline-block; margin-left: 6px; font-weight: 400; }
	p, h2 span, small, .filters span, [role=status] { font-size: 13px; color: var(--muted); }
	small { display: block; font-weight: 400; margin-top: 3px; }
	[role=status], [role=alert] { padding: 18px; }
	[role=alert] { color: #ff939f; }
	.layout { display: grid; grid-template-columns: 238px minmax(0,1fr); align-items: start; gap: 16px; margin-top: 18px; }
	aside, header, .matrix { background: #101824; border-radius: 14px; border: 1px solid var(--line); }
	aside { padding: 8px; position: sticky; top: 12px; max-height: calc(100dvh - 120px); overflow: auto; }
	aside h2 { padding: 8px 10px 12px; font-size: 15px; }
	aside button, .jobs button { display: block; width: 100%; border-radius: 9px; text-align: left; padding: 10px; border: 1px solid transparent; font-weight: 500; }
	aside small { font-family: monospace; font-size: 12px; }
	select { display: none; }
	button:disabled { cursor: wait; opacity: .65; }
	button[aria-pressed]:hover:not(:disabled) { background: #1b283b; }
	button[aria-pressed=true] { background: #162b44; border-color: #355a84; color: var(--accent); }
	section { display: grid; gap: 14px; grid-template-columns: minmax(0,1fr); }
	header { padding: 16px; }
	.jobs { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap: 9px; margin-top: 14px; }
	.jobs button { display: flex; flex-direction: column; padding: 12px; }
	.jobs button[aria-pressed=false] { background: #0d1520; border-color: var(--line); }
	.jobs strong { font-size: 23px; font-weight: 550; margin-top: 4px; }
	.filters { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding: 14px; }
	.terminal-input { font-size: 14px; border-radius: 8px; padding: 8px 10px; min-width: 0; width: min(320px,100%); }
	table { width: 100%; table-layout: fixed; }
	th, td { text-align: center; padding: 10px 6px; border-top: 1px solid var(--line); }
	th { background: #152031; color: #c2cfe2; font-weight: 500; font-size: 13px; }
	th:first-child, td:first-child { width: 44%; text-align: left; padding-inline: 14px; }
	code { font-size: 13px; }
	tbody tr:hover { background: #152031; }
	td span { display: inline-block; width: 23px; color: var(--muted); }
	.yes { background: #12312e; border-radius: 6px; color: #5fe3b9; }
	@container tools (max-width: 965px) {
		.layout { grid-template-columns: minmax(0,1fr); }
		aside { display: none; }
		select.terminal-input { display: block; width: 100%; }
	}
	@container tools (max-width: 710px) {
		.jobs { grid-template-columns: repeat(2,minmax(0,1fr)); }
		thead { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); overflow: hidden; }
		table, tbody { display: block; }
		tbody tr { display: grid; padding: 12px; gap: 7px 14px; grid-template-columns: repeat(2,minmax(0,1fr)); border-top: 1px solid var(--line); }
		td:first-child { grid-column: 1 / -1; width: auto; padding: 0; }
		td { border: none; padding: 0; }
		td[data-label] { display: flex; align-items: center; justify-content: space-between; }
		td[data-label]::before { content: attr(data-label); font-size: 12px; color: var(--muted); }
		td span { flex-shrink: 0; }
	}
</style>
