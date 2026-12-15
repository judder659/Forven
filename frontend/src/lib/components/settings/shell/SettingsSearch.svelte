<script lang="ts">
  import { SETTINGS_MANIFEST, SETTINGS_SUBSECTIONS, type SettingsEntry } from '$lib/settings/manifest';
  import { searchSettings } from '$lib/settings/search';

  export let onPick: ((entry: SettingsEntry) => void) | undefined = undefined;

  let query = '';
  let highlightIndex = -1;
  let wrapperEl: HTMLDivElement;

  // A dedicated save flow must be discoverable without creating a global setting.
  type SectionLink = Pick<SettingsEntry, 'id' | 'area' | 'label' | 'subsection'>;
  const archive = SETTINGS_SUBSECTIONS.find((section) => section.id === 'data-archive');
  function matches(text: string): Array<SettingsEntry | SectionLink> {
    const q = text.trim().toLowerCase();
    const fields: Array<SettingsEntry | SectionLink> = searchSettings(SETTINGS_MANIFEST, text);
    if (archive && q && (archive.label.toLowerCase().includes(q) || ['backup', 'disk space', 'encrypted archive'].includes(q))) {
      fields.unshift({ id: `group-${archive.id}`, area: archive.area, label: archive.label, subsection: archive.id });
    }
    return fields.slice(0, 8);
  }
  $: results = matches(query);
  $: showDropdown = query.trim().length > 0;
  // Reset highlight whenever the query changes.
  $: query, (highlightIndex = -1);

  const subMap = new Map(SETTINGS_SUBSECTIONS.map((s) => [s.id, s]));

  function pick(entry: SettingsEntry | SectionLink) {
    if (typeof window !== 'undefined') {
      window.location.hash = `#${entry.area}/${entry.id}`;
    }
    if ('type' in entry) onPick?.(entry);
    query = '';
    highlightIndex = -1;
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (results.length > 0) {
        highlightIndex = (highlightIndex + 1) % results.length;
      }
    } else if (event.key === 'ArrowUp') {
      if (results.length === 0) return;
      event.preventDefault();
      highlightIndex = highlightIndex <= 0 ? results.length - 1 : highlightIndex - 1;
    } else if (event.key === 'Enter') {
      if (highlightIndex >= 0 && highlightIndex < results.length) {
        event.preventDefault();
        pick(results[highlightIndex]);
      }
    } else if (event.key === 'Escape') {
      event.preventDefault();
      query = '';
      highlightIndex = -1;
    }
  }

  function handleFocusout(event: FocusEvent) {
    const next = event.relatedTarget as Node | null;
    if (!next || (wrapperEl && !wrapperEl.contains(next))) {
      query = '';
      highlightIndex = -1;
    }
  }
</script>

<div class="relative" bind:this={wrapperEl} on:focusout={handleFocusout}>
  <input
    type="search"
    bind:value={query}
    on:keydown={handleKeydown}
    aria-label="Search settings" placeholder="Search settings…"
    role="combobox"
    aria-expanded={showDropdown && results.length > 0}
    aria-controls="settings-search-results"
    aria-autocomplete="list"
    aria-activedescendant={highlightIndex >= 0 && results[highlightIndex]
      ? `settings-search-option-${results[highlightIndex].id}`
      : undefined}
    class="terminal-input w-full"
  />
  {#if showDropdown}
    <ul
      id="settings-search-results"
      role="listbox"
      class="rounded-md absolute z-30 left-0 right-0 mt-1 bg-sc-panel border border-sc-line max-h-96 overflow-y-auto"
    >
      {#if results.length === 0}
        <li class="px-3 py-2 text-xs text-sc-ink3">No matches</li>
      {:else}
        {#each results as entry, i (entry.id)}
          <li
            role="option"
            id={`settings-search-option-${entry.id}`}
            aria-selected={i === highlightIndex}
          >
            <button
              type="button"
              on:click={() => pick(entry)}
              class="w-full text-left px-3 py-2 hover:bg-sc-panel2 text-sm text-sc-ink2 transition-colors"
              class:bg-sc-panel2={i === highlightIndex}
            >
              <span class="text-sc-ink3 font-plex-cond text-[11px] font-medium uppercase tracking-[0.08em]"
                >{entry.area} › {subMap.get(entry.subsection)?.label ?? entry.subsection}</span
              >
              <span class="block text-sc-ink">{entry.label}</span>
            </button>
          </li>
        {/each}
      {/if}
    </ul>
  {/if}
</div>
