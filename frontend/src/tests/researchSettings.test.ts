import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { mount, tick, unmount } from 'svelte';

import ResearchSettingsPanel from '../lib/components/settings/ResearchSettingsPanel.svelte';
import type { ResearchSettings } from '$lib/api';

type MountedComponent = ReturnType<typeof mount>;

function buildSettings(): ResearchSettings {
	return {
		external_benchmarking_enabled: true,
		allowed_external_source_types: ['reddit', 'youtube', 'blog', 'github', 'forum', 'book', 'paper'],
	};
}

function buildSettingsWithCustomSource(): ResearchSettings {
	return {
		...buildSettings(),
		allowed_external_source_types: [...buildSettings().allowed_external_source_types, 'podcast'],
	};
}

async function flush(): Promise<void> {
	await Promise.resolve();
	await tick();
}

describe('ResearchSettingsPanel', () => {
	let target: HTMLDivElement;
	let app: MountedComponent | null = null;

	beforeEach(() => {
		target = document.createElement('div');
		document.body.appendChild(target);
	});

	afterEach(() => {
		if (app) {
			unmount(app);
			app = null;
		}
		target.remove();
	});

	it('requires an explicit zero to switch off coverage', async () => {
		const saves: ResearchSettings[] = [];
		app = mount(ResearchSettingsPanel, { target, props: { draft: buildSettings(), onsave: e => saves.push(e.detail) } });
		const input = target.querySelector<HTMLInputElement>('[data-testid="research-min-feed-coverage-pct"]')!;
		const save = target.querySelector<HTMLButtonElement>('[data-testid="research-save"]')!;
		for (const value of ['', '101', '-1', '0']) {
			input.value = value;
			input.dispatchEvent(new Event('input', { bubbles: true }));
			await flush();
			expect(save.disabled).toBe(value !== '0');
			save.click();
		}
		expect(saves).toHaveLength(1);
		expect(saves[0].candidate_min_feed_coverage_pct).toBe(0);
	});

	it.each([undefined, 0, 3, 8])('keeps the family allowance (%s) when editing a manual cutoff', async (allowance) => {
		const saves: ResearchSettings[] = [];
		const draft = buildSettings();
		if (allowance !== undefined) draft.research_holdout = { max_family_shots: allowance };
		app = mount(ResearchSettingsPanel, {
			target, props: { draft, onsave: (event) => saves.push(event.detail) },
		});
		await flush();
		expect(target.textContent).toContain('before live probation');
		const input = target.querySelector<HTMLInputElement>('[data-testid="research-holdout-allowance"]')!;
		expect(input.valueAsNumber).toBe(allowance ?? 5);
		const roll = target.querySelector<HTMLSelectElement>('[data-testid="research-holdout-roll"]')!;
		roll.value = 'manual';
		roll.dispatchEvent(new Event('change', { bubbles: true }));
		await flush();
		const save = target.querySelector<HTMLButtonElement>('[data-testid="research-save"]')!;
		expect(save.disabled).toBe(true);
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('valid cutoff');
		const date = target.querySelector<HTMLInputElement>('[data-testid="research-holdout-date"]')!;
		date.value = '2026-01-01';
		date.dispatchEvent(new Event('change', { bubbles: true }));
		await flush();
		save.click();
		expect(saves[0]?.research_holdout).toMatchObject({
			enabled: true, roll: 'manual', cutoff: '2026-01-01', max_family_shots: allowance ?? 5,
		});
	});

	it.each(['2026-02-29', '2026-01-01 junk', '9999-12-31'])('does not preview a broken manual date (%s)', async cutoff => {
		const draft = { ...buildSettings(), research_holdout: { roll: 'manual' as const, cutoff } };
		app = mount(ResearchSettingsPanel, { target, props: { draft } });
		await flush();
		expect(target.querySelector<HTMLButtonElement>('[data-testid="research-save"]')?.disabled).toBe(true);
		expect(target.querySelector('[role="alert"]')?.textContent).toContain('valid cutoff');
	});

	it('previews a legacy timestamp using the same UTC day as the family receipts', async () => {
		const draft = { ...buildSettings(), research_holdout: { roll: 'manual' as const, cutoff: '2026-02-01T01:00:00+03:00' } };
		app = mount(ResearchSettingsPanel, { target, props: { draft } });
		await flush();
		expect(target.querySelector('[data-testid="research-holdout-cutoff"]')?.textContent).toContain('2026-01-31');
		expect(target.querySelector<HTMLInputElement>('[data-testid="research-holdout-date"]')?.value).toBe('2026-01-31');
	});

	it('emits the edited research settings payload when saved', async () => {
		const saves: ResearchSettings[] = [];
		app = mount(ResearchSettingsPanel, {
			target,
			props: {
				draft: buildSettings(),
				onsave: (event: CustomEvent<ResearchSettings>) => saves.push(event.detail),
			},
		});
		await flush();

		const benchmarkingToggle = target.querySelector<HTMLInputElement>('[data-testid="research-external-benchmarking"]');
		expect(benchmarkingToggle).not.toBeNull();
		if (!benchmarkingToggle) return;
		benchmarkingToggle.checked = false;
		benchmarkingToggle.dispatchEvent(new Event('change', { bubbles: true }));

		const coverageInput = target.querySelector<HTMLInputElement>('[data-testid="research-min-feed-coverage-pct"]');
		expect(coverageInput).not.toBeNull();
		if (!coverageInput) return;
		coverageInput.value = '70';
		coverageInput.dispatchEvent(new Event('input', { bubbles: true }));

		const redditSourceToggle = target.querySelector<HTMLInputElement>('[data-testid="research-source-reddit"]');
		expect(redditSourceToggle).not.toBeNull();
		if (!redditSourceToggle) return;
		redditSourceToggle.checked = false;
		redditSourceToggle.dispatchEvent(new Event('change', { bubbles: true }));

		target.querySelector<HTMLButtonElement>('[data-testid="research-save"]')?.click();
		await flush();

		expect(saves).toHaveLength(1);
		expect(saves[0].external_benchmarking_enabled).toBe(false);
		expect(saves[0].candidate_min_feed_coverage_pct).toBe(70);
		expect(saves[0].allowed_external_source_types).not.toContain('reddit');
	});

	it('preserves unknown source types while editing known ones', async () => {
		const saves: ResearchSettings[] = [];
		app = mount(ResearchSettingsPanel, {
			target,
			props: {
				draft: buildSettingsWithCustomSource(),
				onsave: (event: CustomEvent<ResearchSettings>) => saves.push(event.detail),
			},
		});
		await flush();

		expect(target.textContent).toContain('podcast');

		const githubSourceToggle = target.querySelector<HTMLInputElement>('[data-testid="research-source-github"]');
		expect(githubSourceToggle).not.toBeNull();
		if (!githubSourceToggle) return;
		githubSourceToggle.checked = false;
		githubSourceToggle.dispatchEvent(new Event('change', { bubbles: true }));

		target.querySelector<HTMLButtonElement>('[data-testid="research-save"]')?.click();
		await flush();

		expect(saves).toHaveLength(1);
		expect(saves[0].allowed_external_source_types).toContain('podcast');
		expect(saves[0].allowed_external_source_types).not.toContain('github');
	});
});
