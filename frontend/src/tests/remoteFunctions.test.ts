// @vitest-environment node
import { expect, test } from 'vitest';
import config from '../../svelte.config.js';

test('keeps the experimental remote function handlers disabled', () => {
	expect(config.kit?.experimental?.remoteFunctions).toBe(false);
});
