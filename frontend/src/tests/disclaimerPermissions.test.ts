import { afterEach, it, expect } from 'vitest';
import { render, screen, cleanup } from '@testing-library/svelte';
import Banner from '$lib/components/RiskDisclaimerBanner.svelte';

afterEach(() => { cleanup(); localStorage.clear(); });

it('does not claim simulation while status loads or carry a simulation acknowledgement into mainnet', async () => {
	localStorage.setItem('forven.risk_disclaimer.ack', '1');
	const view = render(Banner, { props: { armed: null } });
	expect(await screen.findByRole('alert')).toHaveTextContent('permissions unknown');
	await view.rerender({ armed: false });
	expect(screen.queryByRole('alert')).toBeNull();
	await view.rerender({ armed: true });
	expect(screen.getByRole('alert')).toHaveTextContent('Mainnet enabled');
});
