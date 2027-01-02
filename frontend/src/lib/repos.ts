// How a repository's indexing state reads in the app.

import type { Repo } from "./types";

/** How much of a ready repository can be searched by meaning, while that is unfinished.
 * `running`: embedding is going on now (else it was interrupted and indexing again finishes it). */
export interface MeaningSearch {
  percent: number;
  etaSeconds: number | null;
  running: boolean;
}

export function meaningSearch(repo: Repo): MeaningSearch | null {
  if (repo.status !== "ready" || !repo.num_chunks) return null;
  const p = repo.progress;
  const running = p?.stage === "ready" || p?.stage === "embed";
  // A run's progress counts the sections it embeds; the rest of the repo may be done already.
  const left =
    running && p?.total !== undefined && p.current !== undefined
      ? p.total - p.current
      : (repo.vectors_pending ?? 0);
  if (left <= 0) return null;
  // Tests are not embedded by default, so progress counts what will be, not every chunk.
  const total = repo.vectors_total || repo.num_chunks;
  const done = Math.max(total - left, 0);
  return {
    percent: Math.min(99, Math.floor((done / total) * 100)),
    etaSeconds: running ? (p?.eta_seconds ?? null) : null,
    running,
  };
}

/** Whether an indexing job is running for the repository (indexing, or still embedding). */
export function isIndexing(repo: Repo): boolean {
  return (
    repo.status === "pending" ||
    repo.status === "indexing" ||
    meaningSearch(repo)?.running === true
  );
}

/** "indexing 62%", "scanning", "meaning search 40%", or nothing when the repository is ready. */
export function indexingLabel(repo: Repo): string | null {
  if (repo.status === "error") return "failed";
  const meaning = meaningSearch(repo);
  if (meaning?.running) return `meaning search ${meaning.percent}%`;
  if (repo.status !== "indexing" && repo.status !== "pending") return null;
  const p = repo.progress;
  if (p?.total && p.current !== undefined && p.stage === "embed") {
    return `indexing ${Math.min(99, Math.round((p.current / p.total) * 100))}%`;
  }
  return repo.status === "pending" ? "queued" : "indexing";
}

/** The first 7 characters of the indexed commit. */
export function shortSha(repo: Pick<Repo, "head_sha">): string | null {
  return repo.head_sha ? repo.head_sha.slice(0, 7) : null;
}

/** Percent done while embedding (the long part of indexing), else null. */
export function indexPercent(repo: Repo): number | null {
  const p = repo.progress;
  if (!p?.total || p.current === undefined) return null;
  return Math.min(100, Math.round((p.current / p.total) * 100));
}

/** A commit's page on the repository's forge, when the remote is a known web host. */
export function commitUrl(
  repo: Pick<Repo, "web_url" | "forge"> | undefined,
  sha: string,
): string | null {
  if (!repo?.web_url || !sha) return null;
  const base = repo.web_url.replace(/\/+$/, "");
  switch (repo.forge) {
    case "github":
    case "gitea":
    case "azure":
      return `${base}/commit/${sha}`;
    case "gitlab":
      return `${base}/-/commit/${sha}`;
    case "bitbucket":
      return `${base}/commits/${sha}`;
    default:
      return null;
  }
}
