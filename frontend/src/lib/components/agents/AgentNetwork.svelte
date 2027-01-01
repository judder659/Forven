<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { AgentFleet, AgentState, FleetAgent } from '$lib/api/agentsHub';
	import { BRAIN_ID, STATE_META, stateLine, typeLabel } from '$lib/utils/agentsHub/agents';
	import { agentIdentity } from '$lib/utils/agentsHub/identity';
	import AgentAvatar from './AgentAvatar.svelte';
	import { networkOrb } from './networkOrb';

	export let fleet: AgentFleet;
	export let reviewerState: string | null = null;
	export let initialView: 'map' | 'list' = 'map';
	const dispatch = createEventDispatcher<{ open: string; reviewer: void }>();
	let view = initialView;

	type Node = { id: string; name: string; state: AgentState; subtitle: string; detail: string };
	const reviewerId = '@skeptic';
	const order = ['quant-researcher', 'simulation-agent', 'strategy-developer', reviewerId, 'risk-manager', 'full-stack-engineer'];

	function agentNode(agent: FleetAgent): Node {
		const state = agent.enabled ? agent.state : 'paused';
		const run = agent.running[0];
		let subtitle = STATE_META[state].label;
		if (state === 'running' && run) {
			const title = (run.type && typeLabel(run.type)) || run.title || subtitle;
			subtitle = title.charAt(0).toUpperCase() + title.slice(1);
		} else if (agent.pending > 0) {
			subtitle = (state === 'paused' ? 'Paused · ' : '') + agent.pending + ' queued';
		}
		return { id: agent.id, name: agent.name, state, subtitle, detail: stateLine(agent) };
	}

	function network(fleet: AgentFleet, reviewing: boolean) {
		const workers = fleet.agents.filter(a => a.id !== reviewerId).map(agentNode);
		const brain = workers.find(n => n.id === BRAIN_ID);
		// The independent reviewer has no roster account and no agent controls.
		const reviewer: Node = {
			id: reviewerId, name: 'Skeptic', state: reviewing ? 'running' : 'idle',
			subtitle: reviewing ? 'Reviewing evidence' : 'Idle · Reviewer',
			detail: 'Independent review of supplied experiment evidence only',
		};
		const all = [...workers, reviewer];
		const sides = all.filter(n => n.id !== BRAIN_ID);
		const rank = (node: Node) => order.includes(node.id) ? order.indexOf(node.id) : order.length;
		sides.sort((a, b) => rank(a) - rank(b));

		// Keep the core team in the same positions as custom agents are added.
		const first = Math.min(3, Math.ceil(sides.length / 2));
		const columns = [sides.slice(0, first), sides.slice(first, 6)];
		sides.slice(6, 10).forEach((node, i) => columns[i % 2].push(node));
		const nodes = columns.flatMap((column, side) => column.map((node, index) => {
			const offset = (index + .5) / column.length - .5;
			const y = 50 + 94 * offset;
			const end = 48 + 30 * offset;
			return {
				...node, side, y,
				link: side ? `M100 ${y} C70 ${y} 76 ${end} 52 ${end}` : `M0 ${y} C30 ${y} 24 ${end} 48 ${end}`,
			};
		}));
		const counts = (['running', 'idle', 'queued', 'paused'] as const).flatMap(state => {
			const count = all.filter(n => n.state === state).length;
			return count ? [`${count} ${STATE_META[state].label.toLowerCase()}`] : [];
		});
		return {
			brain, reviewer, nodes, extra: sides.length - nodes.length, summary: counts.join(' · '),
			working: all.some(n => n.state === 'running'), rows: Math.max(3, ...columns.map(c => c.length)),
		};
	}

	$: team = network(fleet, reviewerState === 'reviewing' || (fleet.run_counts?.[reviewerId]?.running ?? 0) > 0);
</script>

<section class="network flex min-w-0 flex-col overflow-hidden" aria-label="Agent network" data-testid="agent-network">
	<header class="flex items-center justify-between gap-2">
		<div class="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
			<h2 class="m-0 text-base font-semibold tracking-tight">Agent network</h2>
			{#if fleet.agents.length}
				<span class="summary flex items-center gap-2 text-xs"><i class:working={team.working}></i>{team.summary}</span>
			{/if}
		</div>
		<div class="views flex shrink-0 gap-0.5 p-[3px]" role="group" aria-label="Agent view">
			<button type="button" aria-pressed={view === 'map'} on:click={() => view = 'map'}>
				<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3h6v6H9zM2 16h6v5H2zM16 16h6v5h-6zM12 9v3M5 16v-4h14v4" /></svg>
				Map
			</button>
			<button type="button" aria-pressed={view === 'list'} on:click={() => view = 'list'}>
				<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 6h13M8 12h13M8 18h13M3 6h.6M3 12h.6M3 18h.6" /></svg>
				List
			</button>
		</div>
	</header>
	{#if view === 'list'}
		<div class="min-w-0 flex-1 p-3">
			<slot name="roster" />
			<button type="button" class="reviewer flex w-full items-center gap-3 p-3 text-left" on:click={() => dispatch('reviewer')}>
				<AgentAvatar id={reviewerId} size={30} />
				<span class="grow"><strong>Skeptic</strong><small class="block">{team.reviewer.detail}</small></span>
				<span>{STATE_META[team.reviewer.state].label}</span>
			</button>
		</div>
	{:else if !fleet.agents.length}
		<p class="my-auto p-8 text-center text-sc-ink2">No agents in this roster.</p>
	{:else}
		<div class="map relative mx-auto grow" style:--rows={team.rows}>
			<svg class="links" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
				{#each team.nodes as node (node.id)}
					<g style:color={agentIdentity(node.id).color} class:active={node.state === 'running'} class:paused={node.state === 'paused'}>
						<path d={node.link} vector-effect="non-scaling-stroke" />
						{#if node.state === 'running'}
							<path class="signal" d={node.link} pathLength="100" vector-effect="non-scaling-stroke" style:animation-delay={-node.y / 26 + 's'} />
						{/if}
					</g>
				{/each}
			</svg>
			<canvas class="orb" aria-hidden="true" use:networkOrb></canvas>
			<button
				type="button" class="brain" disabled={!team.brain}
				title={team.brain?.detail ?? 'Brain unavailable'}
				on:click={() => dispatch('open', BRAIN_ID)}
			>
				<span class="core-label">
					<strong class="block truncate text-base">{team.brain?.name ?? 'Brain'}</strong>
					<small class="block truncate">{team.brain?.subtitle ?? 'Unavailable'}</small>
				</span>
			</button>
			{#each team.nodes as node (node.id)}
				<button
					type="button" class="node flex items-center text-left" class:right={node.side}
					class:active={node.state === 'running'} class:paused={node.state === 'paused'}
					style:top={node.y + '%'} style:--tone={agentIdentity(node.id).color}
					title={node.detail}
					aria-label={node.name + ' · ' + (node.state === 'running' ? 'Working · ' : '') + node.subtitle}
					on:click={() => node.id === reviewerId ? dispatch('reviewer') : dispatch('open', node.id)}
				>
					<AgentAvatar id={node.id} />
					<span class="min-w-0 max-w-full">
						<strong class="block truncate">{node.name}</strong>
						<small class="block truncate">
							{#if node.state === 'running'}
								<span class="bars" aria-hidden="true"><i></i><i></i><i></i></span>
							{:else}
								<i class="dot" aria-hidden="true"></i>
							{/if}
							{node.subtitle}
						</small>
					</span>
				</button>
			{/each}
		</div>
		{#if team.extra}
			<button type="button" class="self-center pb-3 text-xs text-[#8dbfff] hover:underline" on:click={() => view = 'list'}>
				View {team.extra} more in list →
			</button>
		{/if}
	{/if}
	<slot name="brief" />
</section>

<style>
	.network {
		container-type: inline-size;
		height: 100%;
		isolation: isolate;
		background: radial-gradient(ellipse at center, #132a45, #0e1b2d 32%, transparent 67%), linear-gradient(115deg, #101a2b, #0a101c 62%, #101929);
		border: 1px solid #253146;
		border-radius: 14px;
		color: #e9f1fe;
	}
	header { padding: 16px 16px 0; }
	.summary { color: #a4b5cc; }
	.summary i, .dot { display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
	.summary .working { color: #56dfbe; box-shadow: 0 0 0 4px #47e3bf12, 0 0 9px #45e9ac52; }
	.views { border-radius: 8px; background: #080e18; border: 1px solid #243147; }
	.views button {
		display: flex; align-items: center; justify-content: center; gap: 6px;
		color: #a4b5cc; font-size: 12px; font-weight: 550; border-radius: 5px; padding: 5px 10px; line-height: 16px;
	}
	.views svg { width: 14px; height: 14px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linejoin: round; stroke-linecap: round; }
	.views button:hover, .reviewer:hover { color: white; background: #1c2a3d; }
	.views button[aria-pressed=true] { color: #ecf5ff; background: #21314a; box-shadow: inset 0 0 0 1px #37507366; }
	button:focus-visible { outline: 2px solid #8dbfff; outline-offset: 3px; }
	.reviewer { border-radius: 8px; margin-top: 6px; }
	small { font-size: 12px; color: #a4b5cc; line-height: 1.35; }
	.map {
		--node-width: min(29%, 234px);
		--diameter: min(20cqw, 182px);
		width: min(92%, 1070px);
		min-height: calc(var(--rows) * clamp(102px, 13cqw, 123px));
	}
	.map::before {
		content: ''; position: absolute; inset: 0 -10%; pointer-events: none;
		background-image: radial-gradient(#9ab8e128 .8px, transparent .95px); background-size: 15px 15px;
		mask-image: linear-gradient(transparent, #000 18%, #000 82%, transparent);
	}
	.links { position: absolute; inset: 0 var(--node-width); width: calc(100% - 2 * var(--node-width)); height: 100%; pointer-events: none; }
	.links path { fill: none; stroke: currentColor; stroke-width: 1.25; opacity: .55; }
	.links .paused path { stroke-dasharray: 4 5; opacity: .36; }
	.links .active path { opacity: .8; }
	.links .active .signal {
		stroke: white; stroke-width: 3; stroke-linecap: round; stroke-dasharray: 1 99;
		filter: drop-shadow(0 0 3px currentColor); animation: travel 3.8s linear infinite;
	}
	@keyframes travel { to { stroke-dashoffset: -100; } }
	.brain, .orb { position: absolute; left: 50%; top: 48%; transform: translate(-50%, -50%); }
	.orb { width: calc(2 * var(--diameter)); aspect-ratio: 1; pointer-events: none; }
	.brain {
		width: var(--diameter); aspect-ratio: 1; border-radius: 50%;
		background: radial-gradient(#368eff22 0%, #245dce33 45%, transparent 70%);
	}
	.brain:hover:enabled { box-shadow: 0 0 41px #459fff35; }
	.core-label { position: absolute; top: calc(100% + 17px); width: 130%; left: -15%; text-align: center; }
	.core-label small { color: #9cbce4; }
	.brain:hover:enabled strong { text-decoration: underline; text-underline-offset: 3px; }
	.node {
		position: absolute; transform: translateY(-50%); width: var(--node-width); height: 66px;
		gap: 10px; border: 1px solid #2b3b53; background: linear-gradient(110deg, #192538, #121c2c);
		border-radius: 11px; padding: 10px; box-shadow: 0 6px 16px #0002, inset 0 1px #ffffff04;
	}
	.node.right { right: 0; }
	.node strong { font-weight: 600; font-size: 14px; letter-spacing: -.15px; }
	.node small { margin-top: 2px; }
	.node:hover, .node:focus-visible {
		border-color: var(--tone); box-shadow: 0 0 20px color-mix(in srgb, var(--tone) 11%, transparent); background: #1a2a40;
	}
	.node::after {
		position: absolute; content: ''; right: -4px; width: 6px; height: 6px; border-radius: 50%;
		background: var(--tone); box-shadow: 0 0 0 3px #101828;
	}
	.node.active::after { box-shadow: 0 0 0 3px #101828, 0 0 10px var(--tone); }
	.node.right::after { left: -4px; right: auto; }
	.node.paused::after { background: #64748b; }
	.dot { margin-right: 4px; vertical-align: 1px; }
	.paused .dot { color: #ffbc73; }
	.bars { display: inline-flex; gap: 2px; align-items: center; height: 12px; margin-right: 3px; vertical-align: -2px; color: #56dfbe; }
	.bars i { width: 2px; height: 6px; background: currentColor; border-radius: 2px; animation: wave 1.2s ease-in-out infinite alternate; }
	.bars i:nth-child(2) { height: 11px; animation-delay: -.85s; }
	.bars i:nth-child(3) { height: 8px; animation-delay: -.4s; }
	@keyframes wave { to { transform: scaleY(.38); } }
	@container (max-width: 770px) {
		.map { width: 95%; --node-width: 30%; --agent-avatar-size: 31px; }
		.node { height: 60px; padding: 8px; gap: 7px; }
		.node strong { font-size: 12.5px; }
		.node small { font-size: 11px; }
	}
	@container (max-width: 620px) {
		header { padding: 12px 12px 0; }
		.summary { width: 100%; font-size: 11px; }
		.views button { padding: 4px 7px; }
		.map { min-height: calc(var(--rows) * 116px); width: 94%; --diameter: 23cqw; --agent-avatar-size: 26px; }
		.node { flex-direction: column; text-align: center; padding: 6px 4px; gap: 4px; height: 90px; justify-content: center; }
		.node strong, .node small { white-space: normal; overflow-wrap: anywhere; display: -webkit-box; line-clamp: 2; -webkit-line-clamp: 2; -webkit-box-orient: vertical; font-size: 11.5px; line-height: 1.15; }
		.node small { font-size: 10.5px; }
		.node::after { top: calc(50% - 3px); }
		.dot, .bars { display: none; }
		.core-label { top: calc(100% + 12px); }
		.core-label strong { font-size: 14px; }
		.core-label small { font-size: 11px; }
	}
	@media (prefers-reduced-motion: reduce) {
		.bars i, .links .active .signal { animation: none; }
	}
</style>
