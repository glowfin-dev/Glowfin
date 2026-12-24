// The project's numbers for the footer, fetched once per build: GitHub stars and PyPI downloads.
// A number that can't be fetched (an offline build, a service that is down) is left out instead
// of failing the build. The site is rebuilt every day, so the numbers are at most a day old.
import { PYPI_PACKAGE, REPO } from '../site.mjs';

export type Stat = { kind: 'stars' | 'downloads'; value: string; label: string; href: string };

const compact = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });

async function fetchJson(url: string, headers: Record<string, string> = {}): Promise<unknown> {
	try {
		const response = await fetch(url, { headers, signal: AbortSignal.timeout(8000) });
		return response.ok ? await response.json() : null;
	} catch {
		return null;
	}
}

/** All-time PyPI downloads, shortened ("2.5k"): pepy.tech's total through shields.io's cache,
 * else the sum of pypistats' daily counts (which keeps 180 days and allows 60 requests an hour
 * per address, shared by GitHub's runners). Both count every download, mirrors included. */
async function downloads(): Promise<string | undefined> {
	const pepy = (await fetchJson(`https://img.shields.io/pepy/dt/${PYPI_PACKAGE}.json`)) as {
		value?: unknown;
	} | null;
	if (typeof pepy?.value === 'string' && /^[\d.]+[kMB]?$/.test(pepy.value)) return pepy.value;
	const pypistats = (await fetchJson(
		`https://pypistats.org/api/packages/${PYPI_PACKAGE}/overall?mirrors=true`,
	)) as { data?: { downloads?: unknown }[] } | null;
	const days = Array.isArray(pypistats?.data) ? pypistats.data : [];
	const total = days.reduce((sum, day) => sum + (typeof day.downloads === 'number' ? day.downloads : 0), 0);
	return total > 0 ? compact.format(total) : undefined;
}

async function load(): Promise<Stat[]> {
	const repo = new URL(REPO).pathname.slice(1);
	const token = process.env.GITHUB_TOKEN; // set on GitHub Actions; avoids the anonymous rate limit
	const [github, pypi] = await Promise.all([
		fetchJson(`https://api.github.com/repos/${repo}`, {
			Accept: 'application/vnd.github+json',
			...(token ? { Authorization: `Bearer ${token}` } : {}),
		}) as Promise<{ stargazers_count?: unknown } | null>,
		downloads(),
	]);

	const stats: Stat[] = [];
	const stars = github?.stargazers_count;
	if (typeof stars === 'number') {
		stats.push({ kind: 'stars', value: compact.format(stars), label: 'stars', href: `${REPO}/stargazers` });
	}
	if (pypi) {
		stats.push({
			kind: 'downloads',
			value: pypi,
			label: 'downloads',
			href: `https://pypi.org/project/${PYPI_PACKAGE}/`,
		});
	}
	return stats;
}

let cached: Promise<Stat[]> | undefined;

/** The footer's numbers; every page of one build shares a single fetch. */
export function projectStats(): Promise<Stat[]> {
	cached ??= load();
	return cached;
}
