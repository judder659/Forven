import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { getLiveFleet } from '$lib/api/dashboard';

export const ssr = false;
// The static adapter generates index.html as the shared shell. Let it own
// that file so a dashboard prerender cannot overwrite the deep-link entry.
export const prerender = false;

export const load: PageLoad = async ({ url, parent }) => {
	const view = url.searchParams.get('view');
	if (view === 'quant_factory' || view === 'quant' || view === 'beta' || view === 'spec') {
		throw redirect(301, '/');
	}

	if (parent && !(await parent()).access?.granted) return { fleet: null };
	// Start the read while loading the page, but let the shell, onboarding and
	// the other dashboard requests start even on a slow or offline connection.
	return { fleet: getLiveFleet().catch(() => null) };
};
