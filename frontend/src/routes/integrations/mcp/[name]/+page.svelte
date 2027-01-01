<script lang="ts">
	import { page } from '$app/stores';
	import { beforeNavigate, goto } from '$app/navigation';
	import IntegrationTabs from '$lib/components/integrations/IntegrationTabs.svelte';
	import { ApiError } from '$lib/api/core';
	import McpCredentialFields from '$lib/components/integrations/McpCredentialFields.svelte';
	import { credentials, privateUrl, savedFields, type CredentialField } from '$lib/utils/mcpServerDraft';
	import {
		getMCPServer, updateMCPServer, deleteMCPServer, listMCPServerTools, testMCPServer,
		type MCPServer, type MCPToolDef, type MCPServerUpdatePayload, type MCPTransport,
	} from '$lib/api/mcp';

	$: name = $page.params.name || '';
	let server: MCPServer | null = null;
	let toolFilter = '';
	let tools: MCPToolDef[] = [];
	let toolsError = '';
	let toolsBusy = false;
	let toolsLoaded = false;
	let loading = true;
	let error = '';
	let request = 0;
	let toggleBusy = false;
	let toggleMsg = '';
	let testBusy = false;
	let testMsg = '';
	let deleteBusy = false;
	let showEdit = false;
	let editTransport: MCPTransport = 'stdio';
	let editCommand = '';
	let replaceArgs = false;
	let editArgs: string[] = [];
	let editUrl = '';
	let editEnv: CredentialField[] = [];
	let editHeaders: CredentialField[] = [];
	let editToolsInclude = '';
	let editToolsExclude = '';
	let editError = '';
	let editBusy = false;
	let expandedSchema: Record<string, boolean> = {};

	$: busy = toggleBusy || deleteBusy || testBusy || toolsBusy || editBusy;
	$: dirty = showEdit && server && (editTransport !== server.transport || editCommand !== (server.command || '')
		|| replaceArgs || editUrl || editToolsInclude !== (server.tools_include || []).join(' ')
		|| editToolsExclude !== server.tools_exclude.join(' ')
		|| editEnv.length !== Object.keys(server.env).length || editHeaders.length !== Object.keys(server.headers).length
		|| [...editEnv, ...editHeaders].some((row) => row.value || !row.saved));

	beforeNavigate((nav) => {
		if (dirty && (nav.willUnload || editBusy || !confirm('Discard unsaved server settings?'))) nav.cancel();
	});

	function confirmProbe(selected: MCPServer): boolean {
		return selected.enabled || confirm(selected.transport === 'stdio'
			? 'Testing starts this disabled server once and runs its command on this computer. Continue?'
			: 'Connect once to this disabled server using the saved headers?');
	}

	async function loadTools() {
		if (!server || busy || !confirmProbe(server)) return;
		const selected = server;
		toolsBusy = true;
		toolsError = '';
		try {
			const result = await listMCPServerTools(selected.name, selected.updated_at);
			if (selected !== server) return;
			tools = result.tools || [];
			toolsLoaded = true;
		} catch (e) {
			if (selected !== server) return;
			tools = [];
			if (e instanceof ApiError && e.status === 409) {
				await load(selected.name);
				if (server?.name === selected.name) toolsError = 'Server settings changed. Review them before checking its tools.';
			} else {
				toolsError = 'Check the configuration, test the connection and retry.';
			}
		} finally {
			toolsBusy = false;
		}
	}

	async function load(selected: string) {
		const id = ++request;
		resetEdit();
		loading = true;
		error = '';
		server = null;
		toolFilter = '';
		tools = [];
		toolsLoaded = false;
		toolsError = '';
		expandedSchema = {};
		testMsg = '';
		toggleMsg = '';
		try {
			if (['.', '..'].includes(selected) || /[\\/?#]/.test(selected)) throw new Error();
			const result = await getMCPServer(selected);
			if (id !== request) return;
			if (result.name !== selected) throw new Error();
			server = result;
			// Reading settings must not launch a subprocess or contact a remote server.
		} catch {
			if (id === request) error = 'Could not read this server. Check its name or return to the server list.';
		} finally {
			if (id === request) loading = false;
		}
	}

	function resetEdit() {
		showEdit = false;
		editArgs = [];
		replaceArgs = false;
		editUrl = '';
		editEnv = [];
		editHeaders = [];
		editError = '';
	}

	function toggleEdit() {
		if (!server || busy) return;
		if (showEdit) {
			if (!dirty || confirm('Discard unsaved server settings?')) resetEdit();
			return;
		}
		editTransport = server.transport;
		editCommand = server.command || '';
		editEnv = savedFields(server.env);
		editHeaders = savedFields(server.headers);
		editToolsInclude = server.tools_include?.join(' ') || '';
		editToolsExclude = server.tools_exclude.join(' ');
		showEdit = true;
	}

	function parseList(raw: string): string[] {
		return raw.split(/[\s,]+/).filter(Boolean);
	}

	async function handleEdit() {
		if (!server || busy || server.name !== name) return;
		const selected = server;
		editError = '';
		const savedInclude = selected.tools_include ?? [];
		const savedExclude = selected.tools_exclude;
		const include = editToolsInclude === savedInclude.join(' ') ? savedInclude : parseList(editToolsInclude);
		const exclude = editToolsExclude === savedExclude.join(' ') ? savedExclude : parseList(editToolsExclude);
		const payload: MCPServerUpdatePayload = {
			expected_updated_at: selected.updated_at,
			tools_include: include.length ? include : null, tools_exclude: exclude,
		};
		try {
			if (editTransport !== selected.transport) payload.transport = editTransport;
			if (editTransport === 'stdio') {
				if (!editCommand.trim()) throw new Error('Enter the command to start this local server.');
				payload.command = editCommand.trim();
				if (replaceArgs) payload.args = editArgs;
				payload.env = credentials(editEnv);
			} else {
				if (editUrl.trim() || !(selected.url_configured || selected.url)) payload.url = privateUrl(editUrl);
				payload.headers = credentials(editHeaders, true);
			}
		} catch (e) {
			editError = e instanceof Error ? e.message : 'Check the server settings.';
			return;
		}
		if ((selected.enabled || editUrl || editCommand !== (selected.command || '') || editTransport !== selected.transport)
			&& !confirm('Save this configuration? Enabled servers reconnect immediately. Check the destination before sharing saved credentials.')) return;
		editBusy = true;
		try {
			await updateMCPServer(selected.name, payload);
			if (selected === server) await load(selected.name);
		} catch {
			if (selected === server) editError = 'Could not save. Check the configuration or reload to review changes made elsewhere.';
		} finally {
			editBusy = false;
		}
	}

	async function handleToggleEnabled() {
		if (!server || busy || showEdit) return;
		const selected = server;
		if (!selected.enabled && !confirm(selected.transport === 'stdio'
			? 'Enable this server and run its command on this computer now and at startup?'
			: 'Enable this server and connect using the saved headers?')) return;
		toggleBusy = true;
		toggleMsg = '';
		try {
			await updateMCPServer(selected.name, { enabled: !selected.enabled, expected_updated_at: selected.updated_at });
			if (selected === server) await load(selected.name);
		} catch {
			if (selected === server) toggleMsg = 'Could not update the server. Refresh and check its configuration.';
		} finally {
			toggleBusy = false;
		}
	}

	async function handleDelete() {
		if (!server || busy || showEdit) return;
		const selected = server;
		if (!confirm(`Delete MCP server '${selected.name}'? This revokes its grants and deletes its saved settings.`)) return;
		deleteBusy = true;
		try {
			await deleteMCPServer(selected.name, selected.updated_at);
			if (selected === server) await goto('/integrations/mcp');
		} catch {
			if (selected === server) toggleMsg = 'Could not delete this server. Refresh before deciding again.';
		} finally {
			deleteBusy = false;
		}
	}

	async function handleTest() {
		if (!server || busy || !confirmProbe(server)) return;
		const selected = server;
		testBusy = true;
		testMsg = '';
		try {
			const response = await testMCPServer(selected.name, selected.updated_at);
			if (selected === server) testMsg = response.ok
				? 'OK · Connection verified'
				: 'Connection failed. Check the command or URL, credentials and server availability.';
		} catch (e) {
			if (selected !== server) return;
			if (e instanceof ApiError && e.status === 409) {
				await load(selected.name);
				if (server?.name === selected.name) testMsg = 'Server settings changed. Review them before testing again.';
			} else {
				testMsg = 'Connection test unavailable. Check that Forven is running and retry.';
			}
		} finally {
			testBusy = false;
		}
	}

	function formatStatusAt(at: string | null): string {
		return at ? new Date(at).toLocaleString() : '';
	}

	$: if (name) void load(name);
</script>
<svelte:head>
	<title>{name} · MCP · Forven</title>
</svelte:head>

<IntegrationTabs active="tool-servers">
<div data-testid="tool-server-detail">
	<a href="/integrations/mcp" class="font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em] text-sc-ink3 hover:text-sc-ink">← All MCP servers</a>

	{#if loading}
		<div class="mt-4 text-xs text-sc-ink3">Loading…</div>
	{:else if error || !server}
		<div class="mt-4 text-xs text-red-400" role="alert">{error || 'Server not found'}
			<button type="button" class="underline" on:click={() => void load(name)}>Retry</button>
		</div>
	{:else}
		<div class="mt-3 work-card connection-header work-heading">
			<div>
				<h2 class="break-all font-semibold">{server.name}</h2>
				<p class="text-xs text-sc-ink3 mt-0.5">
					{server.transport} • {server.enabled ? 'enabled' : 'disabled'}
				</p>
			</div>
			<div class="flex flex-wrap gap-2">
				<button
					class="rounded-md px-3 py-1.5 border border-sc-line2 text-sc-ink2 hover:border-sc-line2 hover:text-sc-ink text-[12px] transition-colors disabled:opacity-50"
					on:click={handleTest}
					disabled={busy || showEdit}
				>
					{testBusy ? 'Testing…' : 'Test connection'}
				</button>
				<button
					class="rounded-md px-3 py-1.5 border border-sc-line2 text-sc-ink2 hover:border-sc-line2 hover:text-sc-ink text-[12px] transition-colors"
					on:click={toggleEdit} disabled={busy}
				>
					{showEdit ? 'Cancel edit' : 'Edit'}
				</button>
				<button
					class="rounded-md px-3 py-1.5 text-[12px] transition-colors disabled:opacity-50 {server.enabled
						? 'border border-yellow-800 text-yellow-400 hover:bg-yellow-500/10'
						: 'border border-sc-line2 text-sc-ink2 hover:border-sc-line2 hover:text-sc-ink'}"
					on:click={handleToggleEnabled}
					disabled={busy || showEdit}
				>
					{server.enabled ? 'Disable' : 'Enable'}
				</button>
				<button
					class="rounded-md px-3 py-1.5 border border-red-900 text-red-500 hover:bg-red-500 hover:text-sc-ink text-[12px] transition-colors disabled:opacity-50"
					on:click={handleDelete}
					disabled={busy || showEdit}
				>
					{deleteBusy ? 'Deleting…' : 'Delete'}
				</button>
			</div>
		</div>

		{#if toggleMsg}
			<div
				class="mt-3 px-3 py-2 text-xs border border-red-900 bg-red-500/5 text-red-400"
			>
				{toggleMsg} <button type="button" class="underline" on:click={() => void load(name)}>Refresh</button>
			</div>
		{/if}

		{#if testMsg}
			<div
				class="mt-3 px-3 py-2 text-xs border"
				class:border-emerald-900={testMsg.startsWith('OK')}
				class:bg-emerald-950={testMsg.startsWith('OK')}
				class:text-emerald-400={testMsg.startsWith('OK')}
				class:border-red-900={!testMsg.startsWith('OK')}
				class:bg-red-950={!testMsg.startsWith('OK')}
				class:text-red-400={!testMsg.startsWith('OK')}
			>
				{testMsg}

			</div>
		{/if}

		{#if showEdit}
			<div class="rounded-md mt-4 border border-sc-line bg-sc-panel p-4">
				<h2 class="text-sm font-semibold mb-2">Edit configuration</h2>
				<p class="mb-3 text-xs text-sc-ink2">Saved private values stay on the server. Leave a value blank to keep it, enter a replacement or remove its row to delete it.</p>
				<div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
					<label class="flex flex-col gap-1">
						<span class="text-sc-ink2">Transport</span>
						<select
							class="rounded-md bg-sc-bg border border-sc-line2 px-2 py-1"
							bind:value={editTransport}
						>
							<option value="stdio">stdio (subprocess)</option>
							<option value="http">http</option>
						</select>
					</label>
					<div></div>
					{#if editTransport === 'stdio'}
						<label class="flex flex-col gap-1 md:col-span-2">
							<span class="text-sc-ink2">Command</span>
							<input
								class="rounded-md bg-sc-bg border border-sc-line2 px-2 py-1 font-mono"
								bind:value={editCommand}
								placeholder="npx"
							/>
						</label>
						<div class="grid min-w-0 gap-2 md:col-span-2">
							<label class="flex items-center gap-2">
								<input type="checkbox" bind:checked={replaceArgs} />
								Replace all arguments ({server.args.length} saved)
							</label>
							{#if replaceArgs}
								<p>Each row is one argument, including its spaces. Remove every row to clear all arguments.</p>
								{#each editArgs as _, index}
									<div class="flex min-w-0 gap-2">
										<input type="password" autocomplete="off" class="min-w-0 flex-1 rounded border border-sc-line2 bg-sc-bg px-2 py-1 font-mono" aria-label={`Argument ${index + 1}`} bind:value={editArgs[index]} />
										<button type="button" aria-label={`Remove argument ${index + 1}`} on:click={() => (editArgs = editArgs.filter((_, j) => j !== index))}>×</button>
									</div>
								{/each}
								<button type="button" class="justify-self-start underline" on:click={() => (editArgs = [...editArgs, ''])}>Add argument</button>
							{/if}
						</div>
						<McpCredentialFields bind:rows={editEnv} disabled={editBusy} />
					{:else}
						<label class="flex flex-col gap-1 md:col-span-2">
							<span class="text-sc-ink2">Server URL</span>
							<input
								class="rounded-md bg-sc-bg border border-sc-line2 px-2 py-1 font-mono"
								type="password" autocomplete="off" bind:value={editUrl}
								placeholder={server.url_configured || server.url ? 'Keep saved URL' : 'https://mcp.example.com/rpc'}
							/>
						</label>
						<McpCredentialFields headers bind:rows={editHeaders} disabled={editBusy} />
					{/if}
					<label class="flex flex-col gap-1">
						<span class="text-sc-ink2">Tools include (space-separated, blank = all)</span>
						<input
							class="rounded-md bg-sc-bg border border-sc-line2 px-2 py-1 font-mono"
							bind:value={editToolsInclude}
							placeholder="read_file write_file"
						/>
					</label>
					<label class="flex flex-col gap-1">
						<span class="text-sc-ink2">Tools exclude (space-separated)</span>
						<input
							class="rounded-md bg-sc-bg border border-sc-line2 px-2 py-1 font-mono"
							bind:value={editToolsExclude}
							placeholder="delete_file"
						/>
					</label>
				</div>
				{#if editError}
					<div class="mt-2 text-xs text-red-400">{editError}</div>
				{/if}
				<div class="mt-3 flex justify-end gap-2">
					<button
						class="px-3 py-1.5 text-[12px] text-sc-ink2 hover:text-sc-ink"
						on:click={toggleEdit}
						disabled={editBusy}
					>
						Cancel
					</button>
					<button
						class="terminal-button-primary text-[12px] disabled:opacity-50"
						on:click={handleEdit}
						disabled={editBusy}
					>
						{editBusy ? 'Saving…' : 'Save changes'}
					</button>
				</div>
			</div>
		{/if}

		<div class="mt-4 grid grid-cols-1 lg:grid-cols-2 gap-4">
			<div class="work-card p-4">
				<h2 class="text-sm font-semibold mb-2">Configuration</h2>
				<dl class="text-xs space-y-1.5">
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Transport</dt>
						<dd class="min-w-0 break-all font-mono">{server.transport}</dd>
					</div>
					{#if server.transport === 'stdio'}
						<div class="flex">
							<dt class="text-sc-ink3 w-32">Command</dt>
							<dd class="font-mono break-all">{server.command || '—'}</dd>
						</div>
						<div class="flex">
							<dt class="text-sc-ink3 w-32">Args</dt>
							<dd class="font-mono break-all">
								{server.args.length ? `${server.args.length} saved privately` : '—'}
							</dd>
						</div>
					{:else}
						<div class="flex">
							<dt class="text-sc-ink3 w-32">URL</dt>
							<dd class="font-mono break-all">{server.url_origin || (server.url_configured || server.url ? 'Saved privately' : '—')}</dd>
						</div>
					{/if}
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Header names</dt>
						<dd class="min-w-0 break-all font-mono">{Object.keys(server.headers).join(', ') || '—'}</dd>
					</div>
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Env keys</dt>
						<dd class="min-w-0 break-all font-mono">
							{Object.keys(server.env).length
								? Object.keys(server.env).join(', ')
								: '—'}
						</dd>
					</div>
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Tools include</dt>
						<dd class="min-w-0 break-all font-mono">
							{server.tools_include?.length ? server.tools_include.join(', ') : 'all'}
						</dd>
					</div>
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Tools exclude</dt>
						<dd class="min-w-0 break-all font-mono">
							{server.tools_exclude.length ? server.tools_exclude.join(', ') : '—'}
						</dd>
					</div>
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Last status</dt>
						<dd>{server.last_status || '—'}</dd>
					</div>
					<div class="flex">
						<dt class="text-sc-ink3 w-32">Last status at</dt>
						<dd>{formatStatusAt(server.last_status_at) || '—'}</dd>
					</div>
					{#if server.last_error}
						<div class="flex">
							<dt class="text-sc-ink3 w-32">Last error</dt>
							<dd class="text-red-400 break-all">The last check failed. Verify the server settings and test again.</dd>
						</div>
					{/if}
				</dl>
			</div>

			<div class="work-card p-4">
				<div class="flex flex-wrap items-center justify-between gap-2 mb-2">
					<h2 class="text-sm font-semibold">
						Discovered tools {toolsLoaded ? `(${tools.length})` : ''}
					</h2>
					<button
						class="px-2 py-0.5 text-[11px] text-sc-ink2 hover:text-sc-ink disabled:opacity-50"
						on:click={loadTools}
						disabled={busy || showEdit}
					>
						{toolsBusy ? 'Checking…' : toolsLoaded ? 'Refresh tools' : 'Check tools'}
					</button>
				</div>
				{#if toolsError}
					<p class="text-xs text-red-400">
						Could not reach server: {toolsError}
					</p>
				{:else if !toolsLoaded}
					<p class="text-xs text-sc-ink3">Checking tools opens a connection{server.transport === 'stdio' ? ' and starts the local command' : ''}. No check has run in this view.</p>
				{:else if tools.length === 0}
					<p class="text-xs text-sc-ink3">Server exposes no tools.</p>
				{:else}
					<input type="search" class="work-select w-full mb-3" aria-label="Filter tools" placeholder="Filter tools" bind:value={toolFilter} />
					<ul class="text-[13px] space-y-3">
						{#each tools.filter(t => t.name.toLowerCase().includes(toolFilter.trim().toLowerCase())) as t (t.name)}
							<li class="border-l border-sc-line2 pl-2">
								<div class="flex items-center gap-2">
									<span class="break-all font-mono text-sc-ink">{t.name}</span>
									{#if t.inputSchema && Object.keys(t.inputSchema).length}
										<button
											class="text-[12px] text-sc-ink2 hover:text-sc-ink"
											on:click={() =>
												(expandedSchema = {
													...expandedSchema,
													[t.name]: !expandedSchema[t.name],
												})}
										>
											{expandedSchema[t.name] ? 'hide schema' : 'schema'}
										</button>
									{/if}
								</div>
								{#if t.description}
									<div class="break-words text-sc-ink3 mt-0.5">{t.description}</div>
								{/if}
								{#if expandedSchema[t.name] && t.inputSchema}
									<pre
										class="rounded-md mt-1 text-[10px] text-sc-ink2 whitespace-pre-wrap break-all bg-sc-bg border border-sc-line p-1.5">{JSON.stringify(
											t.inputSchema,
											null,
											2,
										)}</pre>
								{/if}
							</li>
						{:else}
							<li class="text-sc-ink3">No matching tools.</li>
						{/each}
					</ul>
				{/if}
			</div>
		</div>
	{/if}
</div>
</IntegrationTabs>
