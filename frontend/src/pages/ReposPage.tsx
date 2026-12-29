// Repositories: every indexed repository with its status (and progress while indexing), what was
// indexed, and actions to ask, check docs, index again or remove it.

import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  FileWarning,
  FolderGit2,
  Loader2,
  MessageSquare,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Trash2,
} from "lucide-react";

import { PageHeader } from "../components/shell/PageHeader";
import { RepoStatusDot } from "../components/repos/RepoStatusDot";
import { ConfirmDialog } from "../components/ui/Dialog";
import { Menu } from "../components/ui/Menu";
import { useDeleteRepo, useRepos } from "../hooks/useRepos";
import { useLastError } from "../hooks/useLastError";
import { api, connectionErrorMessage } from "../lib/api";
import { indexPercent, meaningSearch, shortSha } from "../lib/repos";
import type { Repo } from "../lib/types";
import { cn, formatEta, relativeTime } from "../lib/utils";
import { useShell } from "../state/shell";

function RepoRow({ repo }: { repo: Repo }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const remove = useDeleteRepo();
  const [confirming, setConfirming] = useState(false);
  const reindex = useMutation({
    mutationFn: () => api.reindexRepo(repo.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["repos"] }),
  });
  const meaning = meaningSearch(repo);
  const busy =
    repo.status === "indexing" ||
    repo.status === "pending" ||
    meaning?.running === true;
  const percent = indexPercent(repo);
  const eta = formatEta(repo.progress?.eta_seconds);
  const sha = shortSha(repo);

  return (
    <li className="card flex flex-col gap-3 p-4 sm:p-5">
      <div className="flex items-start gap-3">
        <span className="mt-2">
          <RepoStatusDot repo={repo} />
        </span>
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-[15px] font-medium">
            {repo.status === "ready" ? (
              <Link to={`/r/${repo.id}`} className="hover:underline">
                {repo.name}
              </Link>
            ) : (
              repo.name
            )}
          </h2>
          <p
            className="truncate font-mono text-xs text-text-secondary"
            title={repo.source}
          >
            {repo.web_url ?? repo.source}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {repo.status === "ready" && (
            <Link
              to={`/r/${repo.id}`}
              className="btn-secondary min-h-[34px] rounded-lg px-3 text-[13px]"
            >
              <MessageSquare size={14} aria-hidden="true" />
              Ask
            </Link>
          )}
          <Menu
            items={[
              {
                label: "Check the docs",
                icon: <FileWarning size={14} />,
                disabled: repo.status !== "ready",
                onSelect: () => navigate(`/r/${repo.id}/drift`),
              },
              {
                label: "Index again",
                icon: <RefreshCw size={14} />,
                disabled: busy,
                onSelect: () => reindex.mutate(),
              },
              {
                label: "Remove",
                icon: <Trash2 size={14} />,
                danger: true,
                onSelect: () => setConfirming(true),
              },
            ]}
            trigger={(props) => (
              <button
                {...props}
                type="button"
                aria-label={`More for ${repo.name}`}
                className="icon-btn"
              >
                <MoreHorizontal size={17} />
              </button>
            )}
          />
        </div>
      </div>

      {meaning && (
        <p className="text-[13px] text-text-secondary" role="status">
          {meaning.running
            ? `Ready to ask. Adding search by meaning: ${meaning.percent}%${eta ? ` · ${eta}` : ""}`
            : `Ready to ask. Search by meaning covers ${meaning.percent}%; index again to finish it.`}
        </p>
      )}
      {busy && !meaning && (
        <div role="status" aria-live="polite">
          <div className="mb-1.5 flex justify-between gap-3 text-[13px]">
            <span className="truncate text-text-soft">
              {repo.progress?.message ??
                (repo.status === "pending" ? "Waiting to start" : "Indexing")}
            </span>
            <span className="shrink-0 text-text-secondary">
              {percent !== null ? `${percent}%` : ""}
              {eta ? ` · ${eta}` : ""}
            </span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-border-subtle">
            <div
              className={cn(
                "h-full rounded-full bg-accent-grad transition-all duration-500",
                percent === null && "w-1/3 animate-pulse",
              )}
              style={
                percent !== null
                  ? { width: `${Math.max(percent, 3)}%` }
                  : undefined
              }
            />
          </div>
        </div>
      )}
      {repo.status === "error" && (
        <p className="break-words rounded-xl border border-danger/30 bg-danger/5 px-3 py-2 text-sm">
          Indexing failed: {repo.error ?? "unknown error"}
        </p>
      )}
      {reindex.isError && (
        <p className="text-sm text-danger">{reindex.error.message}</p>
      )}

      {repo.status === "ready" && (
        <dl className="flex flex-wrap gap-x-5 gap-y-1 text-[13px] text-text-secondary">
          <div className="flex gap-1">
            <dt className="sr-only">Files</dt>
            <dd>{repo.num_files.toLocaleString()} files</dd>
          </div>
          <div className="flex gap-1">
            <dt className="sr-only">Code sections</dt>
            <dd>{repo.num_chunks.toLocaleString()} sections</dd>
          </div>
          {repo.languages.length > 0 && (
            <div className="flex gap-1">
              <dt className="sr-only">Languages</dt>
              <dd>{repo.languages.slice(0, 5).join(", ")}</dd>
            </div>
          )}
          {sha && (
            <div className="flex gap-1">
              <dt>Commit</dt>
              <dd className="font-mono">{sha}</dd>
            </div>
          )}
          <div className="flex gap-1">
            <dt>Indexed</dt>
            <dd>
              {relativeTime(repo.updated_at) === "just now"
                ? "just now"
                : `${relativeTime(repo.updated_at)} ago`}
            </dd>
          </div>
        </dl>
      )}

      <ConfirmDialog
        open={confirming}
        title={`Remove ${repo.name}?`}
        body={
          <>
            Its index, conversations and doc-drift reports are deleted from
            Glowfin. A clone or snapshot Glowfin made is deleted too; a folder
            of yours is not touched.
          </>
        }
        confirmLabel="Remove"
        pending={remove.isPending}
        onClose={() => setConfirming(false)}
        onConfirm={() =>
          remove.mutate(repo.id, { onSuccess: () => setConfirming(false) })
        }
      />
    </li>
  );
}

export function ReposPage() {
  const repos = useRepos();
  const error = useLastError(repos, "repos");
  const { openDialog } = useShell();
  const list = repos.data ?? [];

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <PageHeader
        title="Repositories"
        subtitle={
          repos.data ? `${list.length} indexed on this computer` : undefined
        }
        actions={
          <button
            type="button"
            onClick={() => openDialog("add-repo")}
            className="btn-primary min-h-[36px] rounded-lg"
          >
            <Plus size={15} aria-hidden="true" />
            Add a repository
          </button>
        }
      />
      <div className="mx-auto w-full max-w-[1240px] px-4 pb-16 pt-4 sm:px-6">
        <div className="max-w-3xl">
          {repos.isLoading && !error && (
            <div className="flex justify-center py-16">
              <Loader2
                size={20}
                className="animate-spin text-text-secondary"
                aria-label="Loading"
              />
            </div>
          )}
          {error && (
            <div className="flex flex-col items-center gap-3 py-10 text-center">
              <p role="alert" className="text-sm text-danger">
                Couldn't load the repositories: {connectionErrorMessage(error)}
              </p>
              <button
                type="button"
                onClick={() => void repos.refetch()}
                className="btn-secondary"
              >
                Try again
              </button>
            </div>
          )}
          {repos.isSuccess && list.length === 0 && (
            <div className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-border-default px-6 py-16 text-center">
              <FolderGit2
                size={32}
                className="text-text-secondary"
                aria-hidden="true"
              />
              <h2 className="text-lg font-medium">No repositories yet</h2>
              <p className="max-w-sm text-sm text-text-secondary">
                Add a folder on this computer or a git URL. Glowfin indexes it
                here, then answers questions about it.
              </p>
              <button
                type="button"
                onClick={() => openDialog("add-repo")}
                className="btn-primary mt-1"
              >
                <Plus size={15} aria-hidden="true" />
                Add repository
              </button>
            </div>
          )}
          <ul className="flex flex-col gap-3">
            {list.map((repo) => (
              <RepoRow key={repo.id} repo={repo} />
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}
