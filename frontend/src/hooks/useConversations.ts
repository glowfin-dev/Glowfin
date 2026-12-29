// react-query hooks for saved conversations: the list for a repository (optionally searched),
// one conversation with its messages, and rename/delete.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, retryInterval } from "../lib/api";
import type { Conversation } from "../lib/types";

export const conversationsKey = (repoId: string) =>
  ["conversations", repoId] as const;
export const conversationKey = (repoId: string, id: string) =>
  ["conversation", repoId, id] as const;

export function useConversations(repoId: string | undefined, q = "") {
  return useQuery({
    queryKey: [...conversationsKey(repoId ?? ""), q],
    queryFn: () => api.listConversations(repoId as string, q),
    enabled: Boolean(repoId),
    placeholderData: (previous) => previous,
  });
}

export function useConversation(
  repoId: string | undefined,
  id: string | undefined,
) {
  return useQuery({
    queryKey: conversationKey(repoId ?? "", id ?? ""),
    queryFn: () => api.getConversation(repoId as string, id as string),
    enabled: Boolean(repoId && id),
    retry: false,
    refetchInterval: ({ state }) => retryInterval(state.error),
  });
}

export function useRenameConversation(repoId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) =>
      api.renameConversation(repoId, id, title),
    onSuccess: (updated: Conversation) => {
      void queryClient.invalidateQueries({
        queryKey: conversationsKey(repoId),
      });
      void queryClient.invalidateQueries({
        queryKey: conversationKey(repoId, updated.id),
      });
    },
  });
}

export function useDeleteConversation(repoId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.deleteConversation(repoId, id),
    onSuccess: (_data, id) => {
      queryClient.removeQueries({ queryKey: conversationKey(repoId, id) });
      void queryClient.invalidateQueries({
        queryKey: conversationsKey(repoId),
      });
    },
  });
}
