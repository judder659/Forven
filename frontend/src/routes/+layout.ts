import { checkAccess } from '$lib/api/browserAccess';
import type { LayoutLoad } from './$types';

export const prerender = true;
export const ssr = false;

// A single lightweight access probe precedes page loaders, websockets and
// background reads. Its result contains only booleans.
export const load: LayoutLoad = async () => ({ access: await checkAccess() });
