// react-query hooks for repository data. The list auto-refetches while any repo is mid-index so
// the UI reflects indexing → ready transitions without a manual reload, and, less often, while a
// ready repo is still being embedded.

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";

import { api, retryInterval } from "../lib/api";
import { isIndexing } from "../lib/repos";
import type { AddRepoRequest, Repo } from "../lib/types";

const REPOS_KEY = ["repos"] as const;

/** Refresh quickly during indexing and slowly during embedding or a server outage. */
function refreshEvery(repos: Repo[], error: Error | null): number | false {
  if (error) return retryInterval(error);
  if (repos.some((r) => r.status === "pending" || r.status === "indexing"))
    return 1500;
  return repos.some(isIndexing) ? 5000 : false;
}

export function useRepos(): UseQueryResult<Repo[]> {
  return useQuery({
    queryKey: REPOS_KEY,
    queryFn: api.listRepos,
    refetchInterval: ({ state }) => refreshEvery(state.data ?? [], state.error),
  });
}

export function useRepo(id: string | undefined): UseQueryResult<Repo> {
  return useQuery({
    queryKey: ["repo", id],
    queryFn: () => api.getRepo(id as string),
    enabled: Boolean(id),
    refetchInterval: ({ state }) =>
      refreshEvery(state.data ? [state.data] : [], state.error),
  });
}

export function useAddRepo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: AddRepoRequest) => api.addRepo(body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: REPOS_KEY }),
  });
}

export function useDeleteRepo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.deleteRepo(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: REPOS_KEY }),
  });
}
