export type CalendarScope = 'live' | 'paper' | 'all';

// Preserve older links from the desk that use ?mode=.
export function calendarScope(url: URL): CalendarScope {
	const choice = (url.searchParams.get('scope') ?? url.searchParams.get('mode'))?.trim().toLowerCase();
	return choice === 'paper' || choice === 'all' ? choice : 'live';
}

export function paperMonitoring(url: URL, paperWorkspace: boolean): boolean {
	switch (url.pathname) {
		case '/paper-trades': return true;
		case '/live-trades': return false;
		case '/risk': return url.searchParams.get('scope') === 'paper';
		case '/pnl-calendar': return calendarScope(url) === 'paper';
		default: return paperWorkspace;
	}
}
