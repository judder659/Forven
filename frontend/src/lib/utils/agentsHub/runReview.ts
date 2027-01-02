import type { ConfirmSpec } from '$lib/components/trading/desk/DeskConfirmDialog.svelte';
import { plural } from './format';

export function runReview(
	kind: 'resume' | 'dismiss',
	ids: number[],
	details: Array<[string, string]>,
	run: ConfirmSpec['run'],
): ConfirmSpec {
	const resume = kind === 'resume';
	const verb = resume ? 'Resume' : 'Dismiss';
	return {
		title: `${verb} ${plural(ids.length, resume ? 'blocked run' : 'run')}?`,
		warn: resume
			? 'Each run continues from its saved checkpoint and uses model spend. Runs whose inputs are still blocked are refused and stay as they are.'
			: 'These runs leave the attention list. Their history and transcripts are kept.',
		rows: [['Run IDs', ids.map(id => '#' + id).join(', ')], ...details],
		cta: `${verb} ${ids.length}`,
		run,
	};
}
