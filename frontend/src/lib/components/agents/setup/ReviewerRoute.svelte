<script lang="ts">
	import { onMount } from 'svelte';
	import { getMainnetResearch, type MainnetResearchStatus } from '$lib/api/mainnetResearch';
	import AgentAvatar from '../AgentAvatar.svelte';
	import { label } from '../missions/display';

	let status: MainnetResearchStatus | null = null;
	let loading = true;

	onMount(async () => {
		try {
			status = await getMainnetResearch();
		} catch {
			// A private or unsupported endpoint supplies no model assignment.
			status = null;
		} finally {
			loading = false;
		}
	});

	function discoveryState(current: MainnetResearchStatus | null): string {
		if (!current?.enabled || current.automation === undefined) return 'Unavailable';
		if (!current.automation?.enabled) return 'Off';
		if (!current.active || current.automation.state === 'suspended') return 'Suspended';
		if (current.hold) return 'On hold';
		return label(current.automation.state || 'unknown');
	}

	$: discovery = status?.enabled ? status.automation : null;
</script>

<section class="reviewer" data-testid="reviewer-route" aria-label="Independent review">
	<div class="role">
		<AgentAvatar id="@skeptic" />
		<div>
			<h3>Independent review · Skeptic</h3>
			<p>Checks supplied evidence for objections. Mission reviews use a separate offline simulation.</p>
		</div>
	</div>
	<div class="route" aria-busy={loading}>
		<p>BTC 4h discovery · {loading ? 'Checking…' : discoveryState(status)}</p>
		{#if discovery?.model}
			<code>{discovery.model}</code>
		{:else if !loading}
			<span>Model not reported</span>
		{/if}
	</div>
	<a href="/agents?tab=tasks&agent=%40skeptic">View review runs <span aria-hidden="true">→</span></a>
</section>

<style>
	.reviewer {
		display: flex;
		flex-wrap: wrap;
		gap: 12px 16px;
		align-items: center;
		width: 100%;
		padding: 16px;
		border: 1px solid #253146;
		border-radius: 14px;
		background: #101723;
		color: #a4b5cc;
		font-size: 12px;
		overflow-wrap: anywhere;
	}
	.role { display: flex; align-items: center; gap: 12px; flex: 1 1 350px; min-width: 0; }
	h3 { font-size: 14px; font-weight: 600; color: #e9f1fe; }
	.route { min-width: 0; max-width: 100%; }
	code { color: #e9f1fe; }
	a { color: #8dbfff; font-weight: 500; }
	a:hover { color: white; text-decoration: underline; text-underline-offset: 3px; }
</style>
