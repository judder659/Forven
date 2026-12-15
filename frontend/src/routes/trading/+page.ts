import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';

export const ssr = false;

// Legacy combined Trades page — split into /paper-trades and /live-trades.
// Redirect by the old ?view= param and carry the ?select= deep-link (used by
// old All Trades blotter links and external bookmarks) to the right page.
export const load: PageLoad = ({ url }) => {
	const view = url.searchParams.get('view');
	// Preserve malformed and repeated targets so the desk can reject them safely.
	const selection = new URLSearchParams();
	for (const key of ['select', 'deskStrategy']) {
		for (const value of url.searchParams.getAll(key)) selection.append(key, value);
	}
	const target = view === 'live' ? '/live-trades' : '/paper-trades';
	const query = selection.size ? `?${selection}` : '';
	redirect(307, `${target}${query}`);
};
