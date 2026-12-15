import { error, redirect } from '@sveltejs/kit';
import { recallTarget } from '$lib/utils/navigationLinks';
import type { PageLoad } from './$types';

export const ssr = false;
export const prerender = false;

// Recall exposes stable row-based links. Open the matching drawer or the
// canonical run page without carrying arbitrary redirect parameters through.
export const load: PageLoad = ({ params }) => {
	const target = recallTarget(params.kind, params.id);
	if (!target) error(404, 'This recall link is invalid. Open Brain to find the decision or run.');
	redirect(307, target);
};
