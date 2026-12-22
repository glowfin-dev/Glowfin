// @ts-check
import { readFileSync } from 'node:fs';
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import { unified } from '@astrojs/markdown-remark';
import remarkBaseLinks from './src/plugins/remark-base-links.mjs';
import { REPO, SITE, BASE, SLACK_INVITE, sidebar } from './src/site.mjs';

// The version shown in the header comes from the Python package itself.
const pyproject = readFileSync(new URL('../pyproject.toml', import.meta.url), 'utf8');
const version = /^version\s*=\s*"([^"]+)"/m.exec(pyproject)?.[1] ?? '';

export default defineConfig({
	site: SITE,
	base: BASE,
	trailingSlash: 'always',
	redirects: { '/slack': SLACK_INVITE },
	markdown: { processor: unified({ remarkPlugins: [[remarkBaseLinks, { base: BASE }]] }) },
	vite: { define: { __GLOWFIN_VERSION__: JSON.stringify(version) } },
	integrations: [
		starlight({
			title: 'Glowfin',
			description:
				'Ask how any repository works and get answers from its checked-out code, with every sentence cited and checked.',
			logo: { src: './src/assets/glowfin.svg', alt: '' },
			favicon: '/favicon.svg',
			social: [
				{ icon: 'slack', label: 'Slack', href: `${BASE}slack/` },
				{ icon: 'github', label: 'GitHub', href: REPO },
			],
			editLink: { baseUrl: `${REPO}/edit/main/website/` },
			lastUpdated: true,
			customCss: ['./src/styles/theme.css'],
			components: {
				Header: './src/components/Header.astro',
				MobileMenuFooter: './src/components/MobileMenuFooter.astro',
				PageTitle: './src/components/PageTitle.astro',
				ThemeSelect: './src/components/ThemeToggle.astro',
			},
			expressiveCode: {
				themes: ['github-dark-default', 'github-light-default'],
				// [dark, light] pairs: the code panels of the site's two themes.
				styleOverrides: {
					borderRadius: '6px',
					codeFontSize: '0.875rem',
					codeBackground: ['#121214', '#f6f6f4'],
					borderColor: ['#28282c', '#e2e2df'],
					frames: {
						frameBoxShadowCssValue: 'none',
						editorTabBarBackground: ['#151517', '#efefed'],
						editorActiveTabBackground: ['#121214', '#f6f6f4'],
						editorActiveTabIndicatorTopColor: ['#ededee', '#18181b'],
						editorTabBarBorderBottomColor: ['#28282c', '#e2e2df'],
						terminalTitlebarBackground: ['#151517', '#efefed'],
						terminalTitlebarBorderBottomColor: ['#28282c', '#e2e2df'],
						terminalBackground: ['#121214', '#f6f6f4'],
					},
				},
			},
			head: [
				{ tag: 'meta', attrs: { property: 'og:image', content: `${SITE}${BASE}og.png` } },
				{ tag: 'meta', attrs: { name: 'twitter:card', content: 'summary_large_image' } },
			],
			sidebar,
		}),
	],
});
