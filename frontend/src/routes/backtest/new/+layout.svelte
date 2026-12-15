<script lang="ts">
	import { page } from '$app/stores';
</script>

<!-- Regular research and the local example must never share editor state. -->
{#key $page.url.search}
	<slot />
{/key}
