import { afterEach, expect, it } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import StrategyLauncher from '$lib/components/strategy/StrategyLauncher.svelte';
import { STRATEGY_TEMPLATES } from '$lib/components/strategy/templates';

afterEach(cleanup);

it('filters strategy templates as the operator types and restores the list when cleared', async () => {
	const launcher = render(StrategyLauncher, { props: { tab: 'templates', templates: STRATEGY_TEMPLATES } });
	const search = launcher.getByRole('searchbox', { name: 'search strategies' });
	const first = STRATEGY_TEMPLATES[0].name;
	const second = STRATEGY_TEMPLATES[1].name;
	await fireEvent.input(search, { target: { value: first.toLowerCase() } });
	expect(launcher.getByText(first)).toBeTruthy();
	expect(launcher.queryByText(second)).toBeNull();
	await fireEvent.input(search, { target: { value: '' } });
	expect(launcher.getByText(second)).toBeTruthy();
});
