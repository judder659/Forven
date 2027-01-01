<script lang="ts">
  import { SETTINGS_AREAS } from '$lib/settings/manifest';
  export let active: string;
  export let onChange: (id: string) => void = () => {};
  /** Areas suppressed from the nav (PORT-GATE-1: dark features hide their tab). */
  export let hiddenAreas: string[] = [];
  function selectArea(event: Event & { currentTarget: HTMLSelectElement }) {
    // A panel with unsaved edits may defer switching until the operator confirms.
    const next = event.currentTarget.value;
    event.currentTarget.value = active;
    onChange(next);
  }
  $: visibleAreas = SETTINGS_AREAS.filter((a) => !hiddenAreas.includes(a.id));
</script>

<select class="terminal-select w-full min-w-0 lg:hidden" aria-label="Settings area" value={active} on:change={selectArea}>
  {#each visibleAreas as area (area.id)}
    <option value={area.id}>{area.label}</option>
  {/each}
  <option value="changed">Only what I changed</option>
</select>
<nav aria-label="Settings areas" class="hidden lg:flex overflow-auto lg:w-52 lg:shrink-0 lg:flex-col gap-1 p-2 lg:sticky top-4 self-start max-h-[calc(100dvh-8rem)]">
  <button
    type="button"
    aria-current={active === 'changed' ? 'page' : undefined}
    data-testid="settings-show-changed"
    on:click={() => onChange('changed')}
    class="text-left text-[12px] px-3 py-2 border-l-2 transition-colors {
      active === 'changed' ? 'border-sc-ink bg-sc-panel2 text-sc-ink' : 'border-transparent text-sc-ink2 hover:text-sc-ink hover:bg-sc-panel2'
    }"
  >
    Only what I changed
  </button>
  <div class="my-1 border-t border-sc-line"></div>
  {#each visibleAreas as area (area.id)}
    <button
      type="button"
      data-area={area.id}
      aria-current={active === area.id ? 'page' : undefined}
      on:click={() => onChange(area.id)}
      class="text-left text-[12px] px-3 py-2 border-l-2 transition-colors {
        active === area.id
          ? (area.danger ? 'border-red-500 bg-sc-panel2 text-red-400' : 'border-sc-ink bg-sc-panel2 text-sc-ink')
          : (area.danger ? 'border-transparent text-red-400/70 hover:text-red-300 hover:bg-sc-panel2' : 'border-transparent text-sc-ink2 hover:text-sc-ink hover:bg-sc-panel2')
      }"
    >
      {area.label}
    </button>
  {/each}
</nav>

<style>
  nav { border: 1px solid #253146; background: #101824; border-radius: 14px; }
  nav button { border-radius: 8px; padding: 9px 11px; font-size: 13.5px; font-weight: 500; border: none; }
  nav button:not([aria-current]):hover { background: #192536; }
  nav button[aria-current] { color: #9ccaff; background: #1d334e; }
  nav button[data-area=danger] { color: #ff94a1; margin-top: 4px; }
  nav button[data-area=danger][aria-current] { background: #3b1f2e; }
  nav button:first-child { display: flex; align-items: center; justify-content: space-between; }
</style>
