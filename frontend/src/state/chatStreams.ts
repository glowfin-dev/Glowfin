// Answers being streamed, shared by every page (see ChatStreamsProvider).

import { createContext, useContext } from "react";

import type { AnswerView, AskError, Focus } from "../lib/types";

export interface LiveTurn {
  id: string;
  repoId: string;
  /** Known once the server opens the stream (a new chat gets its id then). */
  conversationId: string | null;
  question: string;
  /** Answering the last question again, in place of its answer. */
  regenerate: boolean;
  /** How many saved messages come before this turn. */
  baseCount: number;
  focus: Focus | null;
  answer: AnswerView;
}

export interface StartTurn {
  repoId: string;
  conversationId: string | null;
  originalMessageId?: number;
  question: string;
  deep: boolean;
  regenerate?: boolean;
  baseCount: number;
  focus?: Focus | null;
}

export interface ConversationFailure {
  messageId: number;
  error: AskError;
  deep: boolean;
}

interface ChatStreamsValue {
  turns: LiveTurn[];
  failures: Record<string, Record<string, ConversationFailure>>;
  /** Start answering; returns the live turn's id. */
  start: (turn: StartTurn) => string;
  stop: (turnId: string) => void;
  /** Forget a turn that was never saved (a new chat that failed before it began). */
  dismiss: (turnId: string) => void;
}

export const ChatStreamsContext = createContext<ChatStreamsValue | null>(null);

export function useChatStreams(): ChatStreamsValue {
  const value = useContext(ChatStreamsContext);
  if (!value)
    throw new Error("useChatStreams must be used inside ChatStreamsProvider");
  return value;
}
