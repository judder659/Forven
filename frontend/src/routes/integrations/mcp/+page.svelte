<script lang="ts">
	import { onMount } from 'svelte';
	import { beforeNavigate } from '$app/navigation';
	import McpCredentialFields from '$lib/components/integrations/McpCredentialFields.svelte';
	import { credentials, privateUrl, type CredentialField } from '$lib/utils/mcpServerDraft';
	import IntegrationTabs from '$lib/components/integrations/IntegrationTabs.svelte';
	import { ApiError } from '$lib/api/core';
	import {
		listMCPServers,
		createMCPServer,
		deleteMCPServer,
		testMCPServer,
		type MCPServer,
		type MCPTransport,
	} from '$lib/api/mcp';

	let search = '';
	let servers: MCPServer[] = [];
	let loading = true;
	let loadError = '';

	let showCreate = false;
	let createName = '';
	let createTransport: MCPTransport = 'stdio';
	let createCommand = '';
	let createArgs: string[] = [''];
	let createUrl = '';
	let createEnabled = true;
	let createEnv: CredentialField[] = [{ key: '', value: '' }];
	let createHeaders: CredentialField[] = [{ key: '', value: '' }];
	let createToolsInclude = '';
	let createToolsExclude = '';
	let createError = '';
	let creating = false;

	let busyName = '';
	let testResult: Record<string, { ok: boolean; msg: string; revision: string | null }> = {};
	let actionError = '';
	let deleteReview: Pick<MCPServer, 'name' | 'updated_at'> | null = null;
	let loadRequest = 0;

	async function load() {
		const request = ++loadRequest;
		loading = true;
		loadError = '';
		try {
			const r = await listMCPServers();
			if (request === loadRequest) servers = r.servers || [];
		} catch {
			if (request !== loadRequest) return;
			loadError = 'Check that Forven is running and you have access.';
			servers = [];
		} finally {
			if (request === loadRequest) loading = false;
		}
	}

	function resetCreate() {
		createName = '';
		createTransport = 'stdio';
		createCommand = '';
		createArgs = [''];
		createUrl = '';
		createEnabled = true;
		createEnv = [{ key: '', value: '' }];
		createHeaders = [{ key: '', value: '' }];
		createToolsInclude = '';
		createToolsExclude = '';
		createError = '';
	}

	$: dirty = showCreate && Boolean(createName || createCommand || createUrl || createArgs.some(Boolean)
		|| createTransport !== 'stdio' || !createEnabled || [...createEnv, ...createHeaders].some((row) => row.key || row.value)
		|| createToolsInclude || createToolsExclude);

	beforeNavigate((nav) => {
		if (dirty && (nav.willUnload || creating || !confirm('Discard unsaved server settings?'))) nav.cancel();
	});

	function toggleCreate() {
		if (creating || (dirty && !confirm('Discard unsaved server settings?'))) return;
		resetCreate();
		showCreate = !showCreate;
	}

	function parseToolList(s: string): string[] {
		return s
			.split(',')
			.map((t) => t.trim())
			.filter((t) => t.length > 0);
	}

	async function handleCreate() {
		if (creating) return;
		createError = '';
		if (!createName.trim()) {
			createError = 'Name is required.';
			return;
		}
		if (createTransport === 'stdio' && !createCommand.trim()) {
			createError = 'Command is required for stdio transport.';
			return;
		}
		if (createTransport === 'http' && !createUrl.trim()) {
			createError = 'URL is required for http transport.';
			return;
		}
		let url: string | null = null;
		let env: Record<string, string> = {};
		let headers: Record<string, string> = {};
		try {
			if (createTransport === 'http') {
				url = privateUrl(createUrl);
				headers = credentials(createHeaders, true) as Record<string, string>;
			} else {
				env = credentials(createEnv) as Record<string, string>;
			}
		} catch (e) {
			createError = e instanceof Error ? e.message : 'Check the credential names.';
			return;
		}
		if (createEnabled && !confirm(createTransport === 'stdio'
			? 'Enabling this server runs its command on this computer now and at startup. Only continue if you trust it.'
			: 'Connect to this server and send any configured authentication headers?')) return;
		creating = true;
		try {
			const argsArr = createTransport === 'stdio' ? createArgs.filter((arg) => arg.length > 0) : [];
			const include = parseToolList(createToolsInclude);
			await createMCPServer({
				name: createName.trim(),
				transport: createTransport,
				command: createTransport === 'stdio' ? createCommand.trim() : null,
				args: argsArr,
				env, url, headers,
				enabled: createEnabled,
				tools_include: include.length ? include : null,
				tools_exclude: parseToolList(createToolsExclude),
			});
			showCreate = false;
			resetCreate();
			await load();
		} catch {
			createError = 'Could not add this server. Check the name, transport and connection details, then retry.';
		} finally {
			creating = false;
		}
	}

	async function handleDelete() {
		if (!deleteReview || busyName || loading) return;
		const { name, updated_at } = deleteReview;
		deleteReview = null;
		if (!servers.some(server => server.name === name && server.updated_at === updated_at)) {
			actionError = `“${name}” changed since you opened this confirmation. Review the current configuration before deleting.`;
			return;
		}
		actionError = '';
		busyName = name;
		try {
			await deleteMCPServer(name, updated_at);
			await load();
		} catch {
			actionError = `Could not delete “${name}”. Refresh and check its settings before deciding again.`;
		} finally {
			busyName = '';
		}
	}

	async function handleTest(name: string) {
		if (busyName) return;
		const item = servers.find((s) => s.name === name);
		if (!item || (!item.enabled && !confirm(item.transport === 'stdio'
			? 'Testing starts this disabled server once and runs its command on this computer. Continue?'
			: 'Connect once to this disabled server using the saved headers?'))) return;
		actionError = '';
		busyName = name;
		try {
			const r = await testMCPServer(name, item.updated_at);
			testResult[name] = {
				ok: r.ok, revision: item.updated_at,
				msg: r.ok ? 'Connection verified' : 'Check the server settings and credentials.',
			};
			testResult = { ...testResult };
			// Refresh persisted status / tool count so the table reflects reality.
			await load();
		} catch (e) {
			if (e instanceof ApiError && e.status === 409) {
				await load();
				actionError = `“${name}” changed. Review its current settings before testing again.`;
			} else {
				testResult[name] = { ok: false, msg: 'Check that Forven is running and try again.', revision: item.updated_at };
				testResult = { ...testResult };
			}
		} finally {
			busyName = '';
		}
	}

	function formatStatus(s: MCPServer): string {
		if (!s.last_status) return '—';
		const at = s.last_status_at ? new Date(s.last_status_at).toLocaleString() : '';
		return `${s.last_status}${at ? ' • ' + at : ''}`;
	}

	function statusClass(s: MCPServer): string {
		if (s.last_status === 'ok') return 'text-green-400';
		if (s.last_status === 'error') return 'text-red-400';
		return 'text-sc-ink2';
	}

	onMount(load);
</script>

<svelte:head>
	<title>Integrations · Forven</title>
</svelte:head>

<IntegrationTabs active="tool-servers">
<div data-testid="tool-servers">
	<div class="work-card connection-header work-heading mb-4">
		<div>
			<h2 class="font-semibold">Agent Tool Servers</h2>
			<p class="work-sub mt-1 max-w-2xl">
				Give Forven agents tools from an external MCP server. Only add servers you trust.
				Enabling a local server runs its command on this computer. Grant access per agent.
			</p>
		</div>
		<button
			class="terminal-button-primary shrink-0 whitespace-nowrap text-sm" disabled={creating}
			on:click={toggleCreate}
		>
			{showCreate ? 'Cancel' : '+ Add Server'}
		</button>
	</div>

	{#if showCreate}
		<div class="work-card p-4 mb-4">
			<h2 class="text-sm font-semibold mb-3">New MCP Server</h2>
			<div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
				<label class="flex flex-col gap-1">
					<span class="text-sc-ink2">Name</span>
					<input
						class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
						bind:value={createName}
						placeholder="my-fs-server"
					/>
				</label>
				<label class="flex flex-col gap-1">
					<span class="text-sc-ink2">Transport</span>
					<select
						class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded"
						bind:value={createTransport}
					>
						<option value="stdio">stdio (subprocess)</option>
						<option value="http">http</option>
					</select>
				</label>
				{#if createTransport === 'stdio'}
					<label class="flex flex-col gap-1 md:col-span-2">
						<span class="text-sc-ink2">Command</span>
						<input
							class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
							bind:value={createCommand}
							placeholder="npx"
						/>
					</label>
					<div class="flex flex-col gap-1 md:col-span-2">
						<span class="text-sc-ink2">Args (one per row — preserves spaces/quotes)</span>
						{#each createArgs as _, i}
							<div class="flex gap-2">
								<input
									class="min-w-0 flex-1 bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
									type="password" autocomplete="off" aria-label={`Argument ${i + 1}`} bind:value={createArgs[i]}
									placeholder={i === 0 ? '-y' : i === 1 ? '@modelcontextprotocol/server-filesystem' : '/tmp/my dir'}
								/>
								<button
									type="button"
									class="px-2 text-sc-ink3 hover:text-red-300"
									on:click={() => (createArgs = createArgs.filter((_, j) => j !== i))}
									title="Remove arg"
								>
									×
								</button>
							</div>
						{/each}
						<button
							type="button"
							class="self-start text-[11px] text-sc-ink2 hover:text-sc-ink"
							on:click={() => (createArgs = [...createArgs, ''])}
						>
							+ Add arg
						</button>
					</div>
				{:else}
					<label class="flex flex-col gap-1 md:col-span-2">
						<span class="text-sc-ink2">URL</span>
						<input
							class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
							type="password" autocomplete="off" bind:value={createUrl}
							placeholder="https://mcp.example.com/rpc"
						/>
					</label>
					<McpCredentialFields headers bind:rows={createHeaders} disabled={creating} />
				{/if}
				{#if createTransport === 'stdio'}
					<McpCredentialFields bind:rows={createEnv} disabled={creating} />
				{/if}
				<label class="flex flex-col gap-1">
					<span class="text-sc-ink2">Tools include (comma-separated, blank = all)</span>
					<input
						class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
						bind:value={createToolsInclude}
						placeholder="read_file, list_dir"
					/>
				</label>
				<label class="flex flex-col gap-1">
					<span class="text-sc-ink2">Tools exclude (comma-separated)</span>
					<input
						class="bg-sc-bg border border-sc-line2 px-2 py-1 rounded font-mono"
						bind:value={createToolsExclude}
						placeholder="write_file"
					/>
				</label>
				<label class="flex items-center gap-2 md:col-span-2">
					<input type="checkbox" bind:checked={createEnabled} />
					<span class="text-sc-ink2">Enabled (register tools immediately)</span>
				</label>
			</div>
			{#if createError}
				<div class="mt-2 text-xs text-red-400">{createError}</div>
			{/if}
			<div class="mt-3 flex justify-end gap-2">
				<button
					class="px-3 py-1.5 text-[12px] text-sc-ink2 hover:text-sc-ink"
					on:click={toggleCreate}
					disabled={creating}
				>
					Cancel
				</button>
				<button
					class="terminal-button-primary text-[12px] disabled:opacity-50"
					on:click={handleCreate}
					disabled={creating}
				>
					{creating ? 'Creating…' : 'Create'}
				</button>
			</div>
		</div>
	{/if}

	{#if actionError}
		<div
			class="mb-4 flex items-start justify-between gap-2 bg-red-950 border border-red-800 text-red-300 text-xs rounded px-3 py-2"
		>
			<span>{actionError} <button type="button" class="underline" on:click={() => { actionError = ''; void load(); }}>Refresh</button></span>
			<button
				class="text-red-400 hover:text-red-200"
				on:click={() => (actionError = '')}
				aria-label="Dismiss"
			>
				×
			</button>
		</div>
	{/if}

	{#if loading}
		<div class="text-xs text-sc-ink3">Loading…</div>
	{:else if loadError}
		<div class="text-xs text-red-400" role="alert">
			Could not load servers. {loadError}
			<button class="ml-1 underline" type="button" on:click={load}>Retry</button>
		</div>
	{:else if servers.length === 0}
		<div class="work-card py-12 px-6 text-center">
			<p class="text-sm text-sc-ink2">No agent tool servers configured.</p>
			<p class="text-xs text-sc-ink3 mt-1">
				Add one only when a Forven agent needs an external tool (e.g. web search during research).
				To connect an external assistant to Forven, open <a class="underline" href="/integrations">AI Clients</a>.
			</p>
		</div>
	{:else}
		<div class="work-card overflow-x-auto">
			<div class="work-card-heading">
				<h2>{servers.filter(s => s.enabled).length} of {servers.length} enabled</h2>
				<input class="work-select" type="search" aria-label="Filter servers" placeholder="Filter servers" bind:value={search} />
			</div>
			<table class="server-list w-full text-[13px]">
				<thead class="bg-sc-bg border-b border-sc-line">
					<tr class="text-left text-sc-ink3">
						<th class="px-3 py-2 font-medium">Name</th>
						<th class="px-3 py-2 font-medium">Transport</th>
						<th class="px-3 py-2 font-medium">Enabled</th>
						<th class="px-3 py-2 font-medium">Tools</th>
						<th class="px-3 py-2 font-medium">Last Status</th>
						<th class="px-3 py-2 font-medium text-right">Actions</th>
					</tr>
				</thead>
				<tbody>
					{#each servers.filter(s => s.name.toLowerCase().includes(search.trim().toLowerCase())) as s (s.name)}
						<tr class="border-t border-sc-line hover:bg-sc-panel2">
							<td data-label="Name" class="px-3 py-2 font-mono break-all">
								<a
									href={`/integrations/mcp/${encodeURIComponent(s.name)}`}
									class="text-sc-ink hover:underline"
								>
									{s.name}
								</a>
							</td>
							<td data-label="Transport" class="px-3 py-2 text-sc-ink2">{s.transport}</td>
							<td data-label="Enabled" class="px-3 py-2">
								{#if s.enabled}
									<span class="text-green-400">on</span>
								{:else}
									<span class="text-sc-ink3">off</span>
								{/if}
							</td>
							<td data-label="Tools" class="px-3 py-2 text-sc-ink2">{s.registered_tool_count ?? 0}</td>
							<td data-label="Last status" class="px-3 py-2 {statusClass(s)}">
								{formatStatus(s)}
								{#if testResult[s.name] && testResult[s.name].revision === s.updated_at}
									<div class="mt-0.5 text-[10px] {testResult[s.name].ok ? 'text-green-300' : 'text-red-300'}">
										test: {testResult[s.name].msg}
									</div>
								{/if}
							</td>
							<td data-label="Actions" class="px-3 py-2 text-right">
								<button
									class="px-2 py-0.5 text-[11px] text-sc-ink2 hover:text-sc-ink disabled:opacity-50"
									on:click={() => handleTest(s.name)}
									disabled={Boolean(busyName)}
								>
									{busyName === s.name ? '…' : 'Test'}
								</button>
								<button
									class="px-2 py-0.5 text-[11px] text-red-400 hover:text-red-300 disabled:opacity-50"
									on:click={() => (deleteReview = { name: s.name, updated_at: s.updated_at })}
									disabled={Boolean(busyName)}
								>
									Delete
								</button>
							</td>
						</tr>
					{:else}
						<tr><td colspan="6" class="p-4 text-sc-ink3">No matching servers.</td></tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}

	{#if deleteReview}
		<div class="fixed inset-0 z-50 flex items-center justify-center bg-sc-bg/60 p-4">
			<div
				class="bg-sc-panel2 border border-sc-line rounded p-4 max-w-sm w-full mx-4"
				role="dialog"
				aria-modal="true"
			>
				<h2 class="text-sm font-semibold mb-2">Delete MCP server</h2>
				<p class="text-xs text-sc-ink2">
					Delete <span class="font-mono text-sc-ink">{deleteReview.name}</span>? This
					revokes all agent grants for it and cannot be undone.
				</p>
				<div class="mt-4 flex justify-end gap-2">
					<button
						class="px-3 py-1.5 text-[12px] text-sc-ink2 hover:text-sc-ink"
						on:click={() => (deleteReview = null)}
					>
						Cancel
					</button>
					<button
						class="px-3 py-1.5 bg-red-800 hover:bg-red-700 text-sc-ink text-[12px] rounded"
						disabled={loading || Boolean(busyName)}
						on:click={handleDelete}
					>
						Delete
					</button>
				</div>
			</div>
		</div>
	{/if}
</div>
</IntegrationTabs>


<style>
	@media (max-width: 680px) {
		.server-list thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
		.server-list, .server-list tbody, .server-list tr { display: block; }
		.server-list td { display: grid; grid-template-columns: 6rem minmax(0, 1fr); text-align: left; }
		.server-list td::before { content: attr(data-label); grid-row: 1 / span 2; color: var(--sc-ink3); font-family: inherit; }
		.server-list td:last-child { display: flex; align-items: center; justify-content: flex-end; gap: 0.75rem; }
		.server-list td:last-child::before { margin-right: auto; }
		.server-list td:last-child button { min-height: 2rem; }
	}
</style>
