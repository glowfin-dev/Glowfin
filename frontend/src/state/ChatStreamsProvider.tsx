// Answers being streamed, kept above the pages so an answer keeps coming in while the user looks
// at another conversation or repository. Each live turn is shown after the saved messages of its
// conversation until the stream ends and the saved copy has been fetched again.

import { useCallback, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { conversationKey, conversationsKey } from "../hooks/useConversations";
import { USAGE_KEY } from "../hooks/useSettings";
import { streamSSE } from "../hooks/useSSE";
import { emptyAnswer } from "../lib/answer";
import { endpoints } from "../lib/api";
import type {
  AnswerView,
  AskError,
  Citation,
  Grounding,
  Usage,
} from "../lib/types";
import {
  ChatStreamsContext,
  type ConversationFailure,
  type LiveTurn,
  type StartTurn,
} from "./chatStreams";

let counter = 0;

/** The message of a failed request: FastAPI's `detail`, or the text as is. */
function requestMessage(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
  } catch {
    // not JSON
  }
  return text || "The request failed.";
}

export function ChatStreamsProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [turns, setTurns] = useState<LiveTurn[]>([]);
  const [failures, setFailures] = useState<
    Record<string, Record<string, ConversationFailure>>
  >({});
  const controllers = useRef(new Map<string, AbortController>());
  const latestTurnIds = useRef(new Map<string, string>());

  const patch = useCallback(
    (id: string, update: (turn: LiveTurn) => LiveTurn) => {
      setTurns((all) => all.map((t) => (t.id === id ? update(t) : t)));
    },
    [],
  );

  const patchAnswer = useCallback(
    (id: string, update: (answer: AnswerView) => Partial<AnswerView>) => {
      patch(id, (t) => ({
        ...t,
        answer: { ...t.answer, ...update(t.answer) },
      }));
    },
    [patch],
  );

  const remove = useCallback((id: string) => {
    controllers.current.delete(id);
    setTurns((all) => all.filter((t) => t.id !== id));
  }, []);

  const start = useCallback(
    (spec: StartTurn): string => {
      const existingConversationId = spec.conversationId;
      if (existingConversationId) {
        setFailures((all) => {
          const repoFailures = { ...all[spec.repoId] };
          delete repoFailures[existingConversationId];
          return { ...all, [spec.repoId]: repoFailures };
        });
      }

      counter += 1;
      const id = `turn-${Date.now()}-${counter}`;
      const originalMessageId = spec.originalMessageId;
      const latestKey = spec.conversationId
        ? JSON.stringify([spec.repoId, spec.conversationId])
        : null;
      if (latestKey) latestTurnIds.current.set(latestKey, id);
      const controller = new AbortController();
      controllers.current.set(id, controller);
      const turn: LiveTurn = {
        id,
        repoId: spec.repoId,
        conversationId: spec.conversationId,
        question: spec.question,
        regenerate: Boolean(spec.regenerate),
        baseCount: spec.baseCount,
        focus: spec.focus ?? null,
        answer: {
          ...emptyAnswer(),
          deep: spec.deep,
          steps: ["Searching the code"],
        },
      };
      // A new chat replaces an earlier new chat of the same repository that never got going.
      setTurns((all) => [
        ...all.filter(
          (t) =>
            !(
              t.repoId === spec.repoId &&
              t.conversationId === null &&
              !t.answer.streaming
            ),
        ),
        turn,
      ]);

      const started = performance.now();
      let conversationId = spec.conversationId;
      let finished = false;
      let failure: AskError | null = null;

      void streamSSE(endpoints.ask(spec.repoId), {
        method: "POST",
        signal: controller.signal,
        body: {
          query: spec.question,
          conversation_id: spec.conversationId ?? undefined,
          deep: spec.deep,
          regenerate: Boolean(spec.regenerate),
          focus: spec.focus ?? undefined,
        },
        onEvent: ({ event, data }) => {
          const d = data as Record<string, unknown>;
          switch (event) {
            case "conversation":
              conversationId = String(d.id);
              patch(id, (t) => ({ ...t, conversationId }));
              void queryClient.invalidateQueries({
                queryKey: conversationsKey(spec.repoId),
              });
              break;
            case "status":
              patchAnswer(id, (a) => {
                const message = String(d.message ?? "");
                const steps =
                  message && a.steps[a.steps.length - 1] !== message
                    ? [...a.steps, message]
                    : a.steps;
                return typeof d.excerpts === "number"
                  ? {
                      steps,
                      read: {
                        excerpts: d.excerpts,
                        files: typeof d.files === "number" ? d.files : null,
                      },
                    }
                  : { steps };
              });
              break;
            case "token":
              patchAnswer(id, (a) => ({
                content: a.content + String(d.text ?? ""),
              }));
              break;
            case "citation":
              patchAnswer(id, (a) => ({
                citations: [...a.citations, d as unknown as Citation],
              }));
              break;
            case "grounding":
              patchAnswer(id, () => ({ grounding: d as unknown as Grounding }));
              break;
            case "usage":
              patchAnswer(id, () => ({ usage: d as unknown as Usage }));
              break;
            case "notice":
              patchAnswer(id, () => ({ notice: String(d.message ?? "") }));
              break;
            case "error": {
              finished = true;
              const askError = d as unknown as AskError;
              failure = askError;
              patchAnswer(id, () => ({ error: askError }));
              break;
            }
            case "done":
              finished = true;
              patchAnswer(id, () => ({
                dropped: Number(d.dropped_sentences ?? 0),
              }));
              break;
            case "message":
              patchAnswer(id, () => ({ messageId: Number(d.id) }));
              break;
            default:
              break;
          }
        },
      })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          finished = true;
          const network = error instanceof TypeError;
          const requestError: AskError = {
            type: network ? "network" : "request_failed",
            message: network
              ? "Couldn't reach the Glowfin server. Is `glowfin serve` still running?"
              : requestMessage(error),
          };
          failure = requestError;
          patchAnswer(id, () => ({ error: requestError }));
        })
        .finally(() => {
          const aborted = controller.signal.aborted;
          patchAnswer(id, (a) => ({
            streaming: false,
            incomplete: !finished && !a.error,
            seconds: Math.round((performance.now() - started) / 100) / 10,
          }));
          void queryClient.invalidateQueries({ queryKey: USAGE_KEY });
          if (!conversationId) return; // nothing was saved: keep showing the turn
          const saved = conversationId;
          // A stopped answer is saved when the server notices the closed connection.
          const settle = aborted
            ? new Promise((r) => setTimeout(r, 500))
            : Promise.resolve();
          void settle
            .then(() =>
              Promise.all([
                queryClient.invalidateQueries({
                  queryKey: conversationKey(spec.repoId, saved),
                }),
                queryClient.invalidateQueries({
                  queryKey: conversationsKey(spec.repoId),
                }),
              ]),
            )
            .finally(() => {
              const failedAnswer = failure;
              if (
                spec.regenerate &&
                !aborted &&
                failedAnswer &&
                originalMessageId !== undefined &&
                latestKey &&
                latestTurnIds.current.get(latestKey) === id
              ) {
                setFailures((all) => ({
                  ...all,
                  [spec.repoId]: {
                    ...all[spec.repoId],
                    [saved]: {
                      messageId: originalMessageId,
                      error: failedAnswer,
                      deep: spec.deep,
                    },
                  },
                }));
              }
              if (latestKey && latestTurnIds.current.get(latestKey) === id)
                latestTurnIds.current.delete(latestKey);
              remove(id);
            });
        });
      return id;
    },
    [patch, patchAnswer, queryClient, remove],
  );

  const stop = useCallback((turnId: string) => {
    controllers.current.get(turnId)?.abort();
  }, []);

  const value = useMemo(
    () => ({ turns, failures, start, stop, dismiss: remove }),
    [turns, failures, start, stop, remove],
  );
  return (
    <ChatStreamsContext.Provider value={value}>
      {children}
    </ChatStreamsContext.Provider>
  );
}
