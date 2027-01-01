<script lang="ts">
	import { tick } from 'svelte';
	import type { TaskAuditEvent, TaskTranscriptMessage } from '$lib/api';
	import AgentIcon from '../agents/AgentIcon.svelte';
	import { traceEntries, tracePreview } from './taskTrace';

	export let tab: string;
	export let transcript: TaskTranscriptMessage[];
	export let toolCalls: Array<Record<string, unknown>>;
	export let auditLog: TaskAuditEvent[];
	export let initialToolIndex: number | null = null;

	let root: HTMLElement;
	let query = '';
	let group = '';
	let errorsOnly = false;
	let expanded = new Set<string>();
	let previousTab = '';
	let openedIndex: number | null = null;

	$: label = tab === 'transcript' ? 'transcript' : tab === 'tools' ? 'tool calls' : 'audit log';
	$: entries = traceEntries(tab, transcript, toolCalls, auditLog);
	$: if (previousTab !== tab) {
		previousTab = tab;
		openedIndex = null;
		reset();
	}
	$: if (tab === 'tools' && initialToolIndex != null && openedIndex !== initialToolIndex && entries[initialToolIndex]) {
		void reveal(initialToolIndex, entries[initialToolIndex].key);
	}

	$: groups = [...new Set(entries.map(row => row.group))];
	$: errors = entries.filter(row => row.error).length;
	$: matches = entries.flatMap(row => {
		if ((group && row.group !== group) || (errorsOnly && !row.error)) return [];
		const preview = tracePreview(row, query);
		return preview == null ? [] : [{ row, preview }];
	});
	$: allExpanded = matches.length > 0 && matches.every(({ row }) => expanded.has(row.key));

	function reset() {
		query = '';
		group = '';
		errorsOnly = false;
	}

	function toggle(keys: string[], open: boolean) {
		const next = new Set(expanded);
		for (const key of keys) {
			if (open) next.add(key);
			else next.delete(key);
		}
		expanded = next;
	}

	async function reveal(index: number, key: string) {
		openedIndex = index;
		reset();
		toggle([key], true);
		await tick();
		if (tab !== 'tools' || openedIndex !== index) return;
		const target = root?.querySelector<HTMLButtonElement>('[data-testid="trace-step-' + (index + 1) + '"]');
		target?.focus({ preventScroll: true });
		target?.scrollIntoView?.({ block: 'center' });
	}
</script>

<section bind:this={root} class="trace" data-testid="task-trace" aria-label={'Task ' + label}>
	{#if entries.length}
		<header>
			<label>
				<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
					<circle cx="10" cy="10" r="7" /><path d="m15 15 6 6" />
				</svg>
				<input type="search" bind:value={query} placeholder={'Search ' + label} aria-label={'Search ' + label} />
			</label>
			{#if groups.length > 1 || group}
				<select bind:value={group} aria-label={'Filter ' + label}>
					<option value="">{tab === 'transcript' ? 'All roles' : tab === 'tools' ? 'All tools' : 'All events'}</option>
					{#each groups as key (key)}<option value={key}>{key}</option>{/each}
				</select>
			{/if}
			{#if errors || errorsOnly}
				<button type="button" class="errors" aria-pressed={errorsOnly} on:click={() => errorsOnly = !errorsOnly}>Errors ({errors})</button>
			{/if}
			<span class="count" role="status">{matches.length} of {entries.length}</span>
			<button type="button" disabled={!matches.length} on:click={() => toggle(matches.map(item => item.row.key), !allExpanded)}>
				{allExpanded ? 'Collapse all' : 'Expand all'}
			</button>
		</header>
		<ol>
			{#each matches as { row, preview } (row.key)}
				{@const open = expanded.has(row.key)}
				<li class:error={row.error}>
					<button class="step" type="button" data-testid={'trace-step-' + row.step} aria-expanded={open} on:click={() => toggle([row.key], !open)}>
						<span class="number">#{row.step}</span>
						<span class="summary">
							<span class="heading">
								<strong>{row.title}</strong>
								{#if row.error}<span class="flag">Error</span>{/if}
								{#if row.meta}<span>{row.meta}</span>{/if}
								{#if row.time}<time>{row.time}</time>{/if}
							</span>
							{#if !open && preview}<span class="preview">{preview}</span>{/if}
						</span>
						<span class="arrow"><AgentIcon name="chevron" /></span>
					</button>
					{#if open}
						<div class="body">
							{#each row.fields as item (item.name)}
								{#if item.name === 'Reasoning' || item.name.endsWith(' details')}
									<details open={!!query.trim() && item.value.toLowerCase().includes(query.trim().toLowerCase())}>
										<summary>{item.name}</summary>
										<pre class:prose={item.prose}>{item.value}</pre>
									</details>
								{:else}
									<div class:fault={item.name === 'Error'}>
										<h3>{item.name}</h3>
										<pre class:prose={item.prose}>{item.value}</pre>
									</div>
								{/if}
							{:else}
								<p>No additional content was recorded.</p>
							{/each}
						</div>
					{/if}
				</li>
			{:else}
				<li class="empty">No matches. <button type="button" on:click={reset}>Clear filters</button></li>
			{/each}
		</ol>
	{:else}
		<p class="empty">No {tab === 'audit' ? 'audit events' : label} recorded for this task.</p>
	{/if}
</section>

<style>
	.trace {
		container: trace / inline-size;
		min-width: 0;
		background: #101824;
		border: 1px solid #253146;
		border-radius: 14px;
		color: #a4b5cc;
		font-size: 13px;
		line-height: 1.5;
		font-variant-numeric: tabular-nums;
	}
	header, label, .heading { display: flex; align-items: center; gap: 10px; }
	header { flex-wrap: wrap; padding: 15px 18px; }
	label, select, header button { border: 1px solid #2b3b53; border-radius: 8px; padding: 7px 10px; color: #ccdaee; background: #0c1420; min-height: 36px; }
	label { flex: 1 1 225px; min-width: 0; }
	input { flex: 1; min-width: 0; outline: none; background: transparent; }
	input::placeholder { color: #92a6c2; }
	select { min-width: 0; max-width: min(235px, 100%); }
	header button { color: #9fc6ff; background: #182539; }
	header button:enabled:hover { background: #21324b; }
	header button:disabled { opacity: .5; }
	.count { margin-left: auto; padding: 0 5px; white-space: nowrap; }
	.empty { padding: 26px 18px; text-align: center; }
	.empty button { color: #8dbfff; }
	ol { list-style: none; margin: 0; padding: 0; }
	li { border-top: 1px solid #233044; }
	li:last-child { border-radius: 0 0 14px 14px; }
	.step {
		display: grid;
		width: 100%;
		grid-template-columns: 38px minmax(0, 1fr) 16px;
		align-items: start;
		gap: 10px;
		text-align: left;
		padding: 14px 18px;
		border-radius: inherit;
	}
	.step:hover { background: #162337; }
	label:focus-within, button:focus-visible, select:focus-visible, summary:focus-visible { outline: 2px solid #8dbfff; outline-offset: 2px; }
	.step:focus-visible { outline-offset: -2px; }
	.number { font-size: 12px; background: #1c2b40; color: #aaccff; text-align: center; border-radius: 6px; padding: 2px; }
	.summary { min-width: 0; }
	.heading { gap: 4px 11px; flex-wrap: wrap; overflow-wrap: anywhere; font-size: 12px; }
	strong { font-size: 14px; color: #e9f1fe; font-weight: 550; }
	time { margin-left: auto; }
	.preview { display: block; margin-top: 4px; color: #adbed4; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
	.arrow { margin-top: 3px; }
	.step[aria-expanded=true] .arrow { transform: rotate(90deg); }
	.errors, .error .preview, .fault :is(h3, pre) { color: #ffaaa2; }
	.flag, .error .number, .errors[aria-pressed=true] { background: #3c232c; color: #ffaaa2; }
	.flag { border-radius: 5px; padding: 1px 7px; }
	.body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; padding: 0 44px 20px 66px; }
	h3, summary { font-size: 12px; font-weight: 500; color: #a9c8f1; }
	summary { cursor: pointer; }
	pre {
		margin: 5px 0 0;
		padding: 13px;
		color: #d1dff0;
		background: #0a111c;
		border-radius: 9px;
		border: 1px solid #233044;
		max-height: 52vh;
		overflow: auto;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		tab-size: 4;
		font-size: 12.5px;
		line-height: 1.65;
	}
	.prose { font-family: inherit; font-size: 14px; }
	@container trace (max-width: 640px) {
		header { padding: 12px; gap: 7px; }
		label { flex-basis: 100%; }
		select { flex: 1; }
		.step { gap: 7px; padding: 12px; grid-template-columns: 34px minmax(0, 1fr) 16px; }
		time { flex-basis: 100%; }
		.body { padding: 0 12px 16px; }
		pre { font-size: 12px; padding: 10px; }
		.count { font-size: 12px; padding: 0; }
	}
</style>
