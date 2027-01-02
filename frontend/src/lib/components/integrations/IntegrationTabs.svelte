<script lang="ts">
	import '$lib/components/ui/workspace.css';
	import AgentIcon from '../agents/AgentIcon.svelte';
	export let active: 'ai-clients' | 'tool-servers' = 'ai-clients';

	const tabs = [
		{
			id: 'ai-clients',
			href: '/integrations',
			label: 'AI Clients',
			description: 'Connect outside assistants to Forven and watch Drop Zone sessions',
		},
		{
			id: 'tool-servers',
			href: '/integrations/mcp',
			label: 'Agent Tool Servers',
			description: 'Connect external MCP tools for Forven agents to call',
		},
	] as const;
</script>

<div class="work-page work-stack integrations" data-testid="integrations">
	<header class="work-heading">
		<h1>Integrations</h1>
		<a class="work-button" href="/agents/toolsets"><AgentIcon name="setup" />Agent permissions</a>
	</header>
	<nav class="work-tabs" aria-label="Integration sections">
		{#each tabs as tab}
			<a href={tab.href} title={tab.description} aria-current={active === tab.id ? 'page' : undefined}>
				<AgentIcon name={tab.id === 'ai-clients' ? 'brief' : 'overview'} />{tab.label}
			</a>
		{/each}
	</nav>
	<slot />
</div>

<style>
	.integrations :global(.connection-header) {
		background: linear-gradient(110deg, #17263b, #101824 65%);
		padding: 18px;
	}
	.integrations :global(:is(input:not([type=checkbox],[type=radio]),textarea,select)) {
		max-width: 100%; min-width: 0; border-radius: 8px; min-height: 36px; font-size: 13px;
	}
	.integrations :global(.connection-header select) { width: min(220px, 100%); }
	.integrations :global(.work-card h2) { color: #e9f1fe; font-size: 15px; }
	.integrations :global(.connection-header h2) { font-size: 18px; }
	.integrations :global(button[aria-expanded]) { gap: 10px; }
	.integrations :global(button[aria-expanded] .font-medium) { color: #e9f1fe; font-size: 14px; font-weight: 600; }
	.integrations :global(pre) { max-width: 100%; overflow: auto; }
</style>
