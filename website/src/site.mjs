// Where the project lives, and the site's navigation. One place, so links never disagree.

export const REPO = 'https://github.com/glowfin-dev/Glowfin';
// GitHub Pages serves the site from /<repository>/; SITE_URL and BASE_PATH override both (a
// custom domain is served from /).
export const SITE = process.env.SITE_URL ?? 'https://glowfin-dev.github.io';
export const BASE = process.env.BASE_PATH ?? '/Glowfin/';

// The community Slack's invite link. Slack's links expire after 30 days: renew it here. Everything
// else links to the site's /slack/ page, which redirects to it.
export const SLACK_INVITE =
	'https://join.slack.com/t/glowfin/shared_invite/zt-4lafbsv9z-dwNe~LLI4xAAGU6QYN3cig';

// The package whose downloads the footer shows.
export const PYPI_PACKAGE = 'glowfin';

// The header's sections. `match` is the path prefix that marks one as the current section.
export const nav = [
	{ label: 'Docs', href: 'docs/', match: 'docs/' },
	{ label: 'Guides', href: 'docs/guides/web-app/', match: 'docs/guides/' },
	{ label: 'Reference', href: 'docs/reference/cli/', match: 'docs/reference/' },
	{ label: 'Benchmarks', href: 'docs/concepts/benchmarks/', match: 'docs/concepts/benchmarks/' },
	{ label: 'Changelog', href: 'docs/project/changelog/', match: 'docs/project/changelog/' },
];

export const sidebar = [
	{ label: 'Getting started', items: [{ slug: 'docs' }, { autogenerate: { directory: 'docs/getting-started' } }] },
	{ label: 'Tutorials', items: [{ autogenerate: { directory: 'docs/tutorials' } }] },
	{ label: 'How-to guides', items: [{ autogenerate: { directory: 'docs/guides' } }] },
	{ label: 'Concepts', items: [{ autogenerate: { directory: 'docs/concepts' } }] },
	{ label: 'Reference', items: [{ autogenerate: { directory: 'docs/reference' } }] },
	{ label: 'Project', items: [{ autogenerate: { directory: 'docs/project' } }] },
];
