<script lang="ts">
	import { agentIdentity } from '$lib/utils/agentsHub/identity';

	export let id: string;
	export let size = 36;
	$: identity = agentIdentity(id);
</script>

<span
	class="avatar inline-flex shrink-0 items-center justify-center"
	style:--tone={identity.color}
	style:--size={size + 'px'}
	aria-hidden="true"
>
	<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
		<path d={identity.path} />
	</svg>
</span>

<style>
	.avatar {
		width: var(--agent-avatar-size, var(--size));
		aspect-ratio: 1;
		color: var(--tone);
		border: 1px solid color-mix(in srgb, var(--tone) 26%, #152032);
		background: linear-gradient(145deg, color-mix(in srgb, var(--tone) 19%, #111d30), color-mix(in srgb, var(--tone) 5%, #0b1321));
		border-radius: 28%;
	}
	svg { width: 60%; height: 60%; }
</style>
