<script lang="ts">
	import type { TaskAuditEvent, TaskContainer, TaskTranscriptMessage } from '$lib/api/lifecycle';
	import AgentIcon from '../agents/AgentIcon.svelte';

	export let tab: string;
	export let task: TaskContainer;
	export let transcript: TaskTranscriptMessage[];
	export let toolCalls: Array<Record<string, unknown>>;
	export let auditLog: TaskAuditEvent[];

	const primary = ['error', 'description', 'input_data', 'output_data', 'decision', 'feedback', 'assigned_by', 'type'];
	let query = '';
	let expanded = false;
	let source = 'task';
	let wrap = true;

	function field(key: string, value: unknown) {
		const raw = typeof value === 'string' ? value : JSON.stringify(value, null, 2) ?? 'undefined';
		const trimmed = raw.trim();
		let text = raw;
		if (typeof value === 'string' && (trimmed.startsWith('{') || trimmed.startsWith('['))) {
			try {
				text = JSON.stringify(JSON.parse(trimmed), null, 2);
			} catch {
				// Some providers return a partial JSON string. Keep the entire recorded text.
			}
		}
		const label = key.replaceAll('_', ' ').replace(/^./, first => first.toUpperCase());
		const empty = value == null || !trimmed;
		const display = !trimmed ? JSON.stringify(raw) : text;
		const long = text !== raw || display.includes('\n') || display.length > 155;
		return { key, label, raw, text: display, empty, long };
	}

	// Use only the supplied audit response. Never reconstruct absent fields
	// from transcript messages or use task input as navigation metadata.
	$: fields = tab === 'data' ? Object.entries(task).map(([key, value]) => field(key, value)) : [];
	$: main = primary.flatMap(key => fields.filter(row => row.key === key && !row.empty));
	$: other = fields.filter(row => !main.includes(row)).sort((a, b) => a.key.localeCompare(b.key));
	$: needle = query.trim().toLowerCase();
	$: visible = needle
		? [...main, ...other].filter(row => [row.key, row.label, row.raw, row.text].some(part => part.toLowerCase().includes(needle)))
		: expanded || !main.length ? [...main, ...other] : main;

	$: sources = [
		{ id: 'task', name: 'Task', data: task },
		{ id: 'audit', name: 'Audit log', data: auditLog },
		{ id: 'tools', name: 'Tool calls', data: toolCalls },
		{ id: 'transcript', name: 'Transcript', data: transcript },
	];
	$: current = sources.find(item => item.id === source) ?? sources[0];
	$: json = tab === 'raw' ? JSON.stringify(current.data, null, 2) : '';
</script>

{#if tab === 'data'}
	<section class="panel" aria-label="Run data">
		<header>
			<h2>Run data <span class="count" aria-live="polite">{visible.length} of {fields.length} fields</span></h2>
			<label class="search">
				<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none">
					<circle cx="10" cy="10" r="7" /><path d="m15 15 6 6" />
				</svg>
				<input type="search" aria-label="Filter task fields and values" placeholder="Find a field or value" bind:value={query} />
			</label>
		</header>
		{#each visible as row (row.key)}
			{#if row.long}
				<details class="entry" class:error={row.key === 'error'}>
					<summary class="line">
						<span class="name" title={row.key}>{row.label}</span>
						<span class="preview">{row.text.slice(0, 155)}{row.text.length > 155 ? '…' : ''}</span>
						<span class="chevron"><AgentIcon name="chevron" size={16} /></span>
					</summary>
					<pre>{row.text}</pre>
					{#if row.raw !== row.text}
						<details class="recorded">
							<summary>Original string</summary>
							<pre>{row.raw}</pre>
						</details>
					{/if}
				</details>
			{:else}
				<div class="line entry" class:error={row.key === 'error'}>
					<span class="name" title={row.key}>{row.label}</span>
					<span class="value" class:empty={row.empty}>{row.text}</span>
				</div>
			{/if}
		{:else}
			<p class="entry px-4 py-6 text-center text-[#a4b5cc]">No matching fields.</p>
		{/each}
		{#if needle || (other.length && main.length)}
			<footer class="entry">
				{#if needle}
					<button type="button" on:click={() => query = ''}>Clear search</button>
				{:else}
					<button type="button" aria-expanded={expanded} on:click={() => expanded = !expanded}>
						{expanded ? 'Show fewer fields' : 'Show ' + other.length + ' more ' + (other.length === 1 ? 'field' : 'fields')}
					</button>
				{/if}
			</footer>
		{/if}
	</section>
{:else if tab === 'raw'}
	<section class="panel" aria-label="Raw JSON">
		<header>
			<div class="sources" role="group" aria-label="JSON source">
				{#each sources as item (item.id)}
					<button type="button" aria-pressed={source === item.id} on:click={() => source = item.id}>
						{item.name}
						{#if Array.isArray(item.data)}<span class="count">{item.data.length}</span>{/if}
					</button>
				{/each}
			</div>
			<label class="flex cursor-pointer items-center gap-2"><input type="checkbox" bind:checked={wrap} />Wrap lines</label>
		</header>
		{#key source}
			<pre class="json" class:nowrap={!wrap}>{json}</pre>
		{/key}
	</section>
{/if}

<style>
	.panel {
		--edge: #253146;
		container-type: inline-size;
		min-width: 0;
		background: #101824;
		border: 1px solid var(--edge);
		border-radius: 14px;
		color: #d9e6fa;
		font-size: 13px;
		line-height: 1.55;
		overflow-wrap: anywhere;
	}
	header, .sources, h2, .search { display: flex; align-items: center; }
	header { padding: 14px 16px; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
	h2 { margin: 0; flex-wrap: wrap; gap: 10px; font-size: 16px; font-weight: 600; color: #e9f1fe; }
	.count { font-size: 12px; font-weight: 400; color: #a4b5cc; font-variant-numeric: tabular-nums; }
	.search {
		gap: 8px; color: #a4b5cc; background: #0b121e; border: 1px solid #32405a;
		border-radius: 8px; width: min(100%, 290px); padding: 0 10px;
	}
	.search input { background: transparent; min-width: 0; flex: 1; color: #e9f1fe; padding: 7px 0; outline: none; }
	.search:focus-within, summary:focus-visible, button:focus-visible { outline: 2px solid #8dbfff; outline-offset: -2px; }
	.entry { border-top: 1px solid var(--edge); }
	.line { display: grid; grid-template-columns: minmax(140px, 23%) minmax(0, 1fr) 16px; gap: 12px; padding: 13px 16px; }
	.name { color: #a4b5cc; font-weight: 500; }
	.value { white-space: pre-wrap; grid-column: 2 / -1; }
	.empty { color: #95a5bd; font-style: italic; }
	.preview { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.error .name { color: #ff9ab3; }
	summary { cursor: pointer; }
	summary.line { list-style: none; }
	summary.line::-webkit-details-marker { display: none; }
	summary.line:hover { background: #192539; }
	.chevron { color: #8dbfff; align-self: center; }
	.entry[open] .preview { display: none; }
	.entry[open] .chevron { grid-column: 3; transform: rotate(90deg); }
	pre {
		white-space: pre-wrap; overflow-wrap: anywhere; max-height: min(60vh, 520px); overflow: auto;
		margin: 0 16px 14px; background: #0b121e; border-radius: 9px; padding: 14px;
		font: 12px/1.65 'IBM Plex Mono', monospace; color: #d4e3f8;
	}
	.recorded summary { color: #8dbfff; padding: 0 16px 12px; }
	footer button { width: 100%; padding: 12px; font-weight: 500; color: #8dbfff; }
	footer button:hover { text-decoration: underline; }
	.sources { flex-wrap: wrap; gap: 4px; }
	.sources button { color: #a4b5cc; padding: 7px 11px; border-radius: 8px; }
	.sources button[aria-pressed=true] { background: #20304a; color: #e9f1fe; }
	.sources button:hover { color: #e9f1fe; }
	.json { max-height: none; margin: 0; border-radius: 0 0 14px 14px; border-top: 1px solid var(--edge); padding: 16px; }
	.nowrap { white-space: pre; }
	@container (max-width: 575px) {
		.line { grid-template-columns: minmax(0, 1fr) 16px; gap: 4px 8px; }
		.value, .preview { grid-column: 1 / -1; grid-row: 2; }
		.chevron, .entry[open] .chevron { grid-column: 2; grid-row: 1; }
		.search { width: 100%; }
		.sources { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); width: 100%; }
		.sources button { padding: 7px; }
	}
</style>
