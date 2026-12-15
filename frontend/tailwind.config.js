/** @type {import('tailwindcss').Config} */
export default {
	content: ['./src/**/*.{html,js,svelte,ts}'],
	theme: {
		extend: {
			colors: {
				// The app's palette: blue-black panels, soft ink levels (named for the strategy
				// container, where the theme started).
				sc: {
					bg: '#0b1018',
					accent: '#85b6ff',
					panel: '#111824',
					panel2: '#182131',
					raise: '#202d41',
					hover: '#172234',
					line: '#253246',
					line2: '#384960',
					ink: '#f1f5fc',
					ink2: '#bdc9db',
					ink3: '#95a6bd',
					ink4: '#8292ab',
				},
			},
			fontFamily: {
				// The app's type: IBM Plex, bundled via @fontsource (imported in the root layout).
				sans: ['"IBM Plex Sans"', 'ui-sans-serif', 'system-ui', '-apple-system', '"Segoe UI"', 'Roboto', 'sans-serif'],
				mono: ['"IBM Plex Mono"', 'ui-monospace', 'SFMono-Regular', 'Menlo', 'Consolas', 'monospace'],
				plex: ['"IBM Plex Sans"', 'ui-sans-serif', 'system-ui', '-apple-system', '"Segoe UI"', 'Roboto', 'sans-serif'],
				'plex-cond': ['"IBM Plex Sans Condensed"', '"IBM Plex Sans"', 'ui-sans-serif', 'system-ui', 'sans-serif'],
				'plex-mono': ['"IBM Plex Mono"', 'ui-monospace', 'SFMono-Regular', 'Menlo', 'Consolas', 'monospace'],
			},
		},
	},
	plugins: [],
};
