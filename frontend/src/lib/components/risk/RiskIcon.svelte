<script lang="ts">
	export let size = 16;
	export let name: string;
	const paths: Record<string, string> = {
  check:'M9 12l2 2 4-4 M12 2l8 3v6c0 5-3 9-8 11-5-2-8-6-8-11V5z',
  warning:'M12 3 1.8 21h20.4L12 3z M12 10v4m0 3v.2',
  halt:'M8 2h8l6 6v8l-6 6H8l-6-6V8z M9.5 9v6m5-6v6',
  grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  pie:'M10 3a9 9 0 1 0 11 11H10z M14 2v8h8a9 9 0 0 0-8-8Z',
  sliders:'M3 7h4m4 0h10M3 17h10m4 0h4 M7 4h4v6H7z M13 14h4v6h-4z',
  pulse:'M2 12h5l3-9 4 18 3-9h5',
  clock:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 7v5l3 2',
  arrow:'M4 12h16m-6-6 6 6-6 6', right:'m9 6 6 6-6 6',
  info:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 11v5m0-9v.3',
  lock:'M5 10h14v11H5z M8 10V7a4 4 0 1 1 8 0v3m-4 5v2',
  close:'M6 6l12 12M6 18 18 6',
  layers:'m12 3 10 5-10 5L2 8z M2 12l10 5 10-5M2 16l10 5 10-5',
  trend:'M3 18l7-7 4 4 7-9m-6 0h6v6',
  eye:'M2 12Q12 -3 22 12 12 27 2 12z M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  offline:'M2 2l20 20M8 5q8-3 14 3M2 8l2-1m1 5 2-1m5-1q4 0 7 2M8 16q4-3 8 0m-4 4h.1'
};
</script>

<svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" class="shrink-0" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
	<path d={paths[name]} />
</svg>
