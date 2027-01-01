<script lang="ts" context="module">
	const paths = {
		overview: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
		missions: 'M20.4 9a9 9 0 1 1-5.3-5.4M17 12a5 5 0 1 1-5-5m0 5 6-6m-1 1V4l3-3v3h3l-3 3z',
		discoveries: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM16 8l-2.5 5.5L8 16l2.5-5.5z',
		tasks: 'M2 12h5l3.5-9 4 18 3-9H22',
		schedules: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 7v5l3.5 2',
		setup: 'M4 6h8m4 0h4M4 12h2m4 0h10M4 18h10m4 0h2M12 4v4M8 10v4m8 2v4',
		plus: 'M12 5v14M5 12h14',
		close: 'M6 6l12 12M6 18 18 6',
		chevron: 'm9 6 6 6-6 6',
		brief: 'M10 3q1 8 9 9-8 1-9 9-1-8-9-9 8-1 9-9ZM19 2v6m-3-3h6',
		refresh: 'M20 10a8 8 0 1 0-1.6 7M20 4v6h-6',
	};
</script>
<script lang="ts">
	export let name: keyof typeof paths;
	export let size = 16;
</script>

<svg aria-hidden="true" class="shrink-0" width={size} height={size} viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none">
	<path d={paths[name]} />
</svg>
