import { describe, expect, it } from 'vitest';
import { linkifyForvenRefs, renderMarkdown } from '../lib/utils/markdown';

describe('renderMarkdown (safe)', () => {
	it('renders basic markdown', () => {
		const html = renderMarkdown('**bold** and `code`');
		expect(html).toContain('<strong>bold</strong>');
		expect(html).toContain('<code>code</code>');
	});

	it('strips <script> tags', () => {
		const html = renderMarkdown('hello <script>alert(1)</script> world');
		expect(html.toLowerCase()).not.toContain('<script');
		expect(html).toContain('hello');
	});

	it('strips inline event handlers', () => {
		const html = renderMarkdown('<img src="x" onerror="alert(1)">');
		expect(html.toLowerCase()).not.toContain('onerror');
	});

	it('strips javascript: links', () => {
		const html = renderMarkdown('[click](javascript:alert(1))');
		expect(html.toLowerCase()).not.toContain('javascript:');
	});

	it('handles empty / nullish input', () => {
		expect(renderMarkdown('')).toBe('');
		// @ts-expect-error testing nullish
		expect(typeof renderMarkdown(undefined)).toBe('string');
	});

	it('linkifies strategy IDs and internal routes while ignoring code spans', () => {
		const linked = linkifyForvenRefs('Check S01234 on /risk and ignore `S09999` and `/data`.');
		expect(linked).toContain('[S01234](/lab/strategy/S01234)');
		expect(linked).toContain('[/risk](/risk)');
		expect(linked).toContain('`S09999`');
		expect(linked).toContain('`/data`');

		const html = renderMarkdown('Inspect S01234 at /lab', { linkifyAppRefs: true });
		expect(html).toContain('href="/lab/strategy/S01234"');
		expect(html).toContain('href="/lab"');
	});
});
