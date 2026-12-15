/** A saved value never enters a browser input. A blank replacement keeps it unchanged. */
export type CredentialField = { key: string; value: string; saved?: boolean };

export function savedFields(values: Record<string, string | null>): CredentialField[] {
	return Object.keys(values).map((key) => ({ key, value: '', saved: true }));
}

export function credentials(rows: CredentialField[], caseInsensitive = false): Record<string, string | null> {
	const keys = new Set<string>();
	const pairs: [string, string | null][] = [];
	for (const row of rows) {
		const key = row.key.trim();
		if (!key && !row.value) continue;
		if (!key || /[\r\n\0]/.test(key) || (caseInsensitive ? /[\s:]/.test(key) : key.includes('='))) {
			throw new Error('Enter a valid name for each credential.');
		}
		const identity = caseInsensitive ? key.toLowerCase() : key;
		if (keys.has(identity)) throw new Error('Remove duplicate credential names before saving.');
		keys.add(identity);
		pairs.push([key, row.saved && !row.value ? null : row.value]);
	}
	return Object.fromEntries(pairs);
}

export function privateUrl(value: string): string {
	const url = value.trim();
	try {
		const parsed = new URL(url);
		if (['http:', 'https:'].includes(parsed.protocol) && !parsed.username && !parsed.password) return url;
	} catch { /* Never include the supplied URL in diagnostics. */ }
	throw new Error('Use an HTTP or HTTPS URL and place credentials in the header fields.');
}
