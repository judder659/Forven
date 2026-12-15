/** Keep the heading and first control below the sticky section menu, including tall panels. */
export function focusSettingsSection(section: HTMLElement): void {
	const heading = section.querySelector<HTMLElement>(':scope > header h2');
	const toggle = heading?.querySelector<HTMLButtonElement>('button[aria-expanded]');
	if (toggle?.getAttribute('aria-expanded') === 'false') toggle.click();
	section.scrollIntoView({ block: 'start' });
	(toggle ?? heading)?.focus({ preventScroll: true });
}
