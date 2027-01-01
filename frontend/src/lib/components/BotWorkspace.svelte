<script lang="ts">
	export let page: 'bot-factory' | 'bot-editor' | 'bot-detail' | 'bot-arena';
</script>

<div class="workspace" data-testid={page}>
	<slot />
</div>

<style>
	.workspace {
		container: factory / inline-size;
		--line: #253146;
		--muted: #a4b5cc;
		--accent: #8dbfff;
		--panel: #101824;
		max-width: 1440px;
		min-width: 0;
		margin: auto;
		padding: clamp(12px,1.65vw,26px) clamp(12px,1.65vw,26px) 36px;
		color: #e9f1fe;
		font-size: 14px;
		font-variant-numeric: tabular-nums;
		overflow-wrap: anywhere;
	}
	.workspace :global(h1) { font-size: 24px; line-height: 1.3; letter-spacing: -.65px; font-weight: 600; }
	.workspace :global(h2) { font-size: 16px; line-height: 1.4; letter-spacing: -.2px; font-weight: 600; }
	.workspace :global(.return-link) { display: inline-block; color: var(--accent); margin-bottom: 8px; font-size: 13px; }
	.workspace :global(.return-link:hover) { text-decoration: underline; }
	.workspace :global(.factory-heading) { display: flex; flex-wrap: wrap; gap: 14px; justify-content: space-between; align-items: center; margin-bottom: 18px; }
	.workspace :global(.factory-heading p) { color: var(--muted); max-width: 85ch; margin-top: 5px; font-size: 13px; }
	.workspace :global(.terminal-card) { background: var(--panel); border-radius: 14px; min-width: 0; }
	.workspace :global(.terminal-card:not(.border-red-900)) { border-color: var(--line); }
	.workspace :global(.terminal-button), .workspace :global(.terminal-button-primary), .workspace :global(.terminal-button-danger) {
		min-height: 35px; min-width: 0; padding: 7px 11px; font-size: 13px; line-height: 1.35; border-radius: 8px;
	}
	.workspace :global(.terminal-button) { color: #c1d3ec; background: #111a28; border-color: #2b3b52; }
	.workspace :global(.terminal-button:hover:not(:disabled)) { color: white; background: #20314a; }
	.workspace :global(.terminal-button-primary) { background: #92c5ff; border-color: #acd2ff; color: #07182c; font-weight: 600; }
	.workspace :global(.terminal-button-primary:hover:not(:disabled)) { background: #b4d8ff; }
	.workspace :global(.terminal-input), .workspace :global(.terminal-select) {
		min-width: 0; min-height: 37px; max-width: 100%; background-color: #0b121d; border-color: #304059; border-radius: 8px; font-size: 14px;
	}
	.workspace :global(.terminal-input:focus), .workspace :global(.terminal-select:focus) { border-color: var(--accent); }
	.workspace :global(button:focus-visible), .workspace :global(a:focus-visible), .workspace :global(summary:focus-visible) { outline: 2px solid var(--accent); outline-offset: 2px; }
	.workspace :global(.font-plex-cond) { font-family: inherit; text-transform: none; letter-spacing: normal; font-weight: 500; }
	.workspace :global(.text-sc-ink3) { color: var(--muted); }
	.workspace :global(.text-\[11px\]), .workspace :global(.text-\[10px\]) { font-size: 12px; }
	.workspace :global(input[type=checkbox]) { accent-color: var(--accent); }
	.workspace :global(.summary-strip) {
		display: grid; gap: 1px; grid-template-columns: repeat(auto-fit, minmax(144px,1fr));
		background: var(--line); border: 1px solid var(--line); border-radius: 14px; overflow: hidden; margin-bottom: 16px;
	}
	.workspace :global(.summary-strip > div) { background: var(--panel); padding: 15px 18px; min-width: 0; }
	.workspace :global(.summary-strip > div:first-child) { background: linear-gradient(120deg,#182b44,var(--panel)); }
	.workspace :global(.summary-strip > div > :first-child) { color: var(--muted); font-size: 13px; }
	.workspace :global(.summary-strip > div > :nth-child(2)) { font-size: 20px; font-weight: 550; margin-top: 4px; }
	.workspace :global(.summary-strip > div > :nth-child(2) span) { font-size: 13px; }
	@container factory (max-width: 850px) {
		.workspace :global(.summary-strip) { grid-template-columns: repeat(3,minmax(0,1fr)); }
	}
	@container factory (max-width: 550px) {
		.workspace :global(h1) { font-size: 21px; }
		.workspace :global(.summary-strip) { grid-template-columns: repeat(2,minmax(0,1fr)); }
		.workspace :global(.summary-strip > div) { padding: 10px 12px; }
		.workspace :global(.summary-strip > div:last-child:nth-child(odd)) { grid-column: 1/-1; }
		.workspace :global(.summary-strip > div > :nth-child(2)) { font-size: 17px; }
	}
</style>
