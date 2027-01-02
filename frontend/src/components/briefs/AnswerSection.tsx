// One answer of a brief: what was done to get it (live while it streams), its claims beside their
// code, anything that went differently, and rating it. A follow-up starts with its question.

import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  CircleSlash,
  Info,
  Loader2,
  RefreshCw,
  ScanSearch,
  Settings as SettingsIcon,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react";

import { conversationKey } from "../../hooks/useConversations";
import { claimId, formatTokens, gapsOf, type Claim } from "../../lib/answer";
import { api } from "../../lib/api";
import type { AnswerView, FailedRetry, Repo } from "../../lib/types";
import { cn, timeAgo } from "../../lib/utils";
import { ClaimRow } from "./ClaimRow";

export interface SectionView {
  key: string;
  question: string;
  askedAt: string | null;
  answer: AnswerView | null;
  /** A follow-up (not the brief's first question). */
  followUp: boolean;
  last: boolean;
}

function SummaryStrip({
  answer,
  claims,
  onStop,
}: {
  answer: AnswerView;
  claims: Claim[];
  onStop?: () => void;
}) {
  if (answer.streaming) {
    const step = answer.steps[answer.steps.length - 1] ?? "Searching the code";
    return (
      <div
        className="flex flex-wrap items-center gap-x-6 gap-y-2 rounded-[10px] border border-border-subtle bg-base px-4 py-3 text-[13px] text-text-soft"
        role="status"
      >
        <span className="flex items-center gap-2" aria-live="polite">
          <Loader2 size={14} className="animate-spin text-accent-purple" />
          {step}
        </span>
        {answer.read && (
          <span>
            {answer.read.excerpts} excerpts
            {answer.read.files ? ` from ${answer.read.files} files` : ""}
          </span>
        )}
        {claims.length > 0 && (
          <span>
            {claims.length} claim{claims.length === 1 ? "" : "s"} so far, each
            citation checked as it arrived
          </span>
        )}
        {onStop && (
          <button
            type="button"
            onClick={onStop}
            className="ml-auto rounded-md px-2 py-1 text-xs text-text-secondary hover:bg-muted hover:text-text-primary"
            title="Stop (Esc)"
          >
            Stop
          </button>
        )}
      </div>
    );
  }

  const checks = claims.map((c) => c.check).filter(Boolean);
  const verified = checks.filter((c) => c?.label === "verified").length;
  const weak = checks.filter((c) => c?.label === "weak").length;
  const unsupported = checks.filter((c) => c?.label === "unsupported").length;
  const all = claims.length > 0 && verified === claims.length;
  const dot = unsupported
    ? "text-danger"
    : weak
      ? "text-warning"
      : "text-success";
  const tokens = answer.usage
    ? answer.usage.prompt_tokens +
      answer.usage.completion_tokens -
      answer.usage.cached_tokens
    : null;

  const n = claims.length;
  const plural = (k: number, word: string) =>
    `${k} ${word}${k === 1 ? "" : "s"}`;
  let verdict: string;
  if (n === 0) verdict = "No claims";
  else if (all)
    verdict = `${plural(n, "claim")}, ${n === 1 ? "verified" : "all verified"} against the code`;
  else if (checks.length === 0)
    verdict = `${plural(n, "claim")}, citations checked`;
  else if (n === 1)
    verdict = `1 claim, ${unsupported ? "not confirmed by" : "partly supported by"} its code`;
  else
    verdict = [
      `${n} claims`,
      `${verified} verified`,
      weak ? `${weak} partly supported` : "",
      unsupported ? `${unsupported} not confirmed` : "",
    ]
      .filter(Boolean)
      .join(", ");

  return (
    <div className="flex flex-wrap items-center gap-x-7 gap-y-2 rounded-[10px] border border-border-subtle bg-base px-4 py-3 text-[13px] text-text-soft">
      {claims.length > 0 && (
        <span>
          <span className={dot} aria-hidden="true">
            ●
          </span>{" "}
          {verdict}
        </span>
      )}
      {answer.read && (
        <span>
          {answer.read.excerpts} excerpt{answer.read.excerpts === 1 ? "" : "s"}{" "}
          read
          {answer.read.files
            ? ` from ${answer.read.files} file${answer.read.files === 1 ? "" : "s"}`
            : ""}
        </span>
      )}
      {answer.dropped > 0 && (
        <span
          title="Sentences whose citations didn't hold up are left out, never shown unchecked"
          className="text-text-secondary"
        >
          {answer.dropped} sentence{answer.dropped === 1 ? "" : "s"} set aside
        </span>
      )}
      {answer.deep && <span className="text-text-secondary">Deep search</span>}
      {answer.usage?.cached_answer ? (
        <span
          className="text-text-secondary"
          title="The same question about the same code was answered before"
        >
          Saved answer, no tokens
        </span>
      ) : (
        tokens !== null && (
          <span className="text-text-secondary">
            {formatTokens(tokens)} tokens
          </span>
        )
      )}
      {answer.seconds !== null && (
        <span className="text-text-secondary">
          {answer.seconds.toFixed(1)} s
        </span>
      )}
    </div>
  );
}

function ProblemBlock({
  answer,
  repoId,
  retry,
  onRetry,
}: {
  answer: AnswerView;
  repoId: string;
  retry?: FailedRetry;
  onRetry?: (deep?: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const reindex = useMutation({
    mutationFn: () => api.reindexRepo(repoId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["repos"] });
      void queryClient.invalidateQueries({ queryKey: ["repo", repoId] });
    },
  });
  const error = retry?.error ?? answer.error;
  if (!error) return null;
  const isDeep = retry ? retry.deep : answer.deep;

  let title = "Something went wrong";
  let body: React.ReactNode = error.message;
  let action: React.ReactNode = onRetry ? (
    <button
      type="button"
      onClick={() => onRetry(retry ? retry.deep : answer.deep || undefined)}
      className="btn-secondary min-h-[32px] rounded-lg text-xs"
    >
      <RefreshCw size={13} aria-hidden="true" /> Try again
    </button>
  ) : null;
  const settings = (
    <Link
      to="/settings#model"
      className="btn-secondary min-h-[32px] rounded-lg text-xs"
    >
      <SettingsIcon size={13} aria-hidden="true" /> Open settings
    </Link>
  );

  switch (error.type) {
    case "not_found":
      title = "Not found in this codebase";
      body = isDeep
        ? "Even a wider search found no code that answers this. Try the names the code uses, or focus on a definition."
        : "No code that answers this came up. Try the names the code uses, or search wider.";
      action =
        onRetry && !isDeep ? (
          <button
            type="button"
            onClick={() => onRetry(true)}
            className="btn-secondary min-h-[32px] rounded-lg text-xs"
          >
            <ScanSearch size={13} aria-hidden="true" /> Search wider
          </button>
        ) : null;
      break;
    case "token_limit":
      title = "The answer reached the token limit";
      break;
    case "validation_failed":
      title = "No answer could be verified";
      body = `Every draft cited lines that didn't hold up (${error.message}). Nothing unverified is shown.`;
      break;
    case "llm_unconfigured":
    case "llm_model_unavailable":
      title = "The language model isn't ready";
      action = settings;
      break;
    case "budget_exhausted":
      title = "Today's token budget is used up";
      action = settings;
      break;
    case "rate_limited":
      title = "The model provider is limiting requests";
      break;
    case "reindex_required":
      title = "This repository needs indexing again";
      action = (
        <button
          type="button"
          onClick={() => reindex.mutate()}
          disabled={reindex.isPending || reindex.isSuccess}
          className="btn-secondary min-h-[32px] rounded-lg text-xs"
        >
          {reindex.isPending ? (
            <Loader2 size={13} className="animate-spin" />
          ) : (
            <RefreshCw size={13} />
          )}
          {reindex.isSuccess ? "Indexing started" : "Index again"}
        </button>
      );
      break;
    case "network":
      title = "Lost the connection";
      break;
    default:
      break;
  }

  const quiet = error.type === "not_found";
  return (
    <div
      role="alert"
      className={cn(
        "flex flex-col gap-2 rounded-[10px] border px-4 py-3 lg:max-w-[calc(41.7%-16px)]",
        quiet ? "border-border-subtle bg-base" : "border-danger/30 bg-danger/5",
      )}
    >
      <p className="flex items-center gap-2 text-sm font-medium text-text-primary">
        {quiet ? (
          <CircleSlash
            size={15}
            className="text-text-secondary"
            aria-hidden="true"
          />
        ) : (
          <AlertTriangle size={15} className="text-danger" aria-hidden="true" />
        )}
        {title}
      </p>
      <p className="text-sm leading-relaxed text-text-soft">{body}</p>
      {action && <div className="flex gap-2">{action}</div>}
    </div>
  );
}

function Rating({
  repoId,
  conversationId,
  answer,
}: {
  repoId: string;
  conversationId: string;
  answer: AnswerView;
}) {
  const queryClient = useQueryClient();
  const [rating, setRating] = useState(answer.feedback);
  const rate = useMutation({
    mutationFn: (next: "up" | "down" | null) =>
      api.rateAnswer(repoId, conversationId, answer.messageId as number, next),
    onMutate: (next) => setRating(next),
    onError: () => setRating(answer.feedback),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: conversationKey(repoId, conversationId),
      }),
  });
  return (
    <span className="flex items-center gap-1 text-xs text-text-secondary">
      <span className="mr-1">Useful?</span>
      <button
        type="button"
        aria-label="Useful answer"
        aria-pressed={rating === "up"}
        onClick={() => rate.mutate(rating === "up" ? null : "up")}
        className={cn(
          "icon-btn h-8 w-8",
          rating === "up" && "text-text-primary",
        )}
      >
        <ThumbsUp size={15} fill={rating === "up" ? "currentColor" : "none"} />
      </button>
      <button
        type="button"
        aria-label="Not useful"
        aria-pressed={rating === "down"}
        onClick={() => rate.mutate(rating === "down" ? null : "down")}
        className={cn(
          "icon-btn h-8 w-8",
          rating === "down" && "text-text-primary",
        )}
      >
        <ThumbsDown
          size={15}
          fill={rating === "down" ? "currentColor" : "none"}
        />
      </button>
    </span>
  );
}

/** What the code read didn't show, and (for the latest answer) a wider search for it. */
function GapNote({
  text,
  onSearchDeeper,
}: {
  text: string;
  onSearchDeeper?: () => void;
}) {
  return (
    <div className="flex items-start gap-3 rounded-[10px] border border-dashed border-border-subtle px-4 py-3">
      <ScanSearch
        size={16}
        className="mt-0.5 shrink-0 text-lure"
        aria-hidden="true"
      />
      <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-3 gap-y-1.5">
        <p className="text-sm leading-relaxed text-text-secondary">
          <span className="font-medium text-text-primary">
            Not in the code read:
          </span>{" "}
          {text}
        </p>
        {onSearchDeeper && (
          <button
            type="button"
            onClick={onSearchDeeper}
            title="Ask again, searching wider and reading twice as much code"
            className="inline-flex min-h-[28px] items-center rounded-md px-2 text-xs text-lure hover:bg-muted"
          >
            Search deeper
          </button>
        )}
      </div>
    </div>
  );
}

interface Props {
  repo: Repo;
  conversationId: string | null;
  section: SectionView;
  claims: Claim[];
  index: number;
  activeClaim: string | null;
  onActivate: (id: string) => void;
  onExpand: (claim: Claim, citeIndex: number, claims: Claim[]) => void;
  onStop?: () => void;
  onRegenerate?: (deep?: boolean) => void;
}

/** Where the first claim will appear, while the answer is being written and checked. */
function ClaimSkeleton() {
  return (
    <div
      aria-hidden="true"
      className="grid animate-pulse grid-cols-1 items-start gap-x-8 gap-y-3 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]"
    >
      <div className="flex gap-3">
        <span className="h-5 w-3 rounded bg-muted/70" />
        <div className="flex flex-1 flex-col gap-2 pt-0.5">
          <span className="h-3.5 w-11/12 rounded bg-muted/70" />
          <span className="h-3.5 w-4/5 rounded bg-muted/70" />
          <span className="h-3.5 w-2/5 rounded bg-muted/50" />
        </div>
      </div>
      <div className="h-36 rounded-[10px] border border-border-subtle bg-void" />
    </div>
  );
}

export function AnswerSection({
  repo,
  conversationId,
  section,
  claims,
  index,
  activeClaim,
  onActivate,
  onExpand,
  onStop,
  onRegenerate,
}: Props) {
  const answer = section.answer;
  const gaps = answer && !answer.streaming ? gapsOf(answer.content) : [];
  const searchDeeper =
    section.last && onRegenerate && answer && !answer.deep
      ? () => onRegenerate(true)
      : undefined;

  return (
    <div className="flex flex-col gap-5">
      {section.followUp && (
        <header className="mt-6 border-t border-border-subtle pt-8">
          <p className="mb-1.5 text-[13px] text-text-secondary">
            Follow-up
            {section.askedAt ? ` · asked ${timeAgo(section.askedAt)}` : ""}
          </p>
          <h2 className="text-[22px] font-semibold leading-snug [text-wrap:balance]">
            {section.question}
          </h2>
        </header>
      )}

      {!answer ? (
        <p className="text-sm text-text-secondary">
          No answer was saved for this question.
        </p>
      ) : (
        <>
          {answer.failedRetry && (
            <ProblemBlock
              answer={answer}
              repoId={repo.id}
              retry={answer.failedRetry}
              onRetry={
                section.last && !answer.streaming ? onRegenerate : undefined
              }
            />
          )}

          {(answer.streaming || claims.length > 0 || answer.read) && (
            <SummaryStrip answer={answer} claims={claims} onStop={onStop} />
          )}

          {claims.length > 0 && (
            <div
              aria-hidden="true"
              className="hidden grid-cols-[minmax(0,5fr)_minmax(0,7fr)] gap-x-8 text-[13px] text-text-secondary lg:grid"
            >
              <span className="border-b border-border-subtle pb-2">
                What the code says
              </span>
              <span className="border-b border-border-subtle pb-2">
                Where it says it
              </span>
            </div>
          )}

          <div className="flex flex-col gap-7">
            {answer.streaming && claims.length === 0 && !answer.error && (
              <ClaimSkeleton />
            )}
            {claims.map((claim) => {
              const id = claimId(index, claim.n);
              return (
                <ClaimRow
                  key={id}
                  id={id}
                  repoId={repo.id}
                  claim={claim}
                  active={activeClaim === id}
                  pending={answer.streaming || !answer.grounding}
                  onActivate={() => onActivate(id)}
                  onExpand={(i) => onExpand(claim, i, claims)}
                />
              );
            })}
          </div>

          {gaps.map((gap) => (
            <GapNote key={gap} text={gap} onSearchDeeper={searchDeeper} />
          ))}

          {answer.notice && (
            <p className="flex items-start gap-2 text-[13px] text-text-secondary">
              <Info size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
              {answer.notice}
            </p>
          )}
          {answer.incomplete && !answer.error && (
            <p className="text-[13px] text-text-secondary">
              Stopped before the answer was finished
              {claims.length ? "; what's shown was checked" : ""}.
            </p>
          )}
          <ProblemBlock
            answer={answer}
            repoId={repo.id}
            onRetry={
              section.last && !answer.streaming ? onRegenerate : undefined
            }
          />

          {!answer.streaming && claims.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              {conversationId && answer.messageId && (
                <Rating
                  repoId={repo.id}
                  conversationId={conversationId}
                  answer={answer}
                />
              )}
              {section.last && onRegenerate && (
                <button
                  type="button"
                  onClick={() => onRegenerate(answer.deep)}
                  title="Ask the model again, skipping the saved answer"
                  className="ml-auto inline-flex min-h-[32px] items-center gap-1.5 rounded-md px-2 text-xs text-text-secondary hover:bg-muted hover:text-text-primary"
                >
                  <RefreshCw size={13} aria-hidden="true" /> Answer again
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
