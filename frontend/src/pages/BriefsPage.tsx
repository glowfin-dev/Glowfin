// Briefs: the open briefs as tabs, and either a new brief (/r/:repoId) or one brief
// (/r/:repoId/c/:conversationId): its question, its claims beside the code they cite, its
// follow-ups, and a box to keep digging. Answers stream in claim by claim.

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Check,
  Copy,
  Download,
  FolderGit2,
  Loader2,
  MoreHorizontal,
  Pencil,
  RefreshCw,
  Trash2,
} from "lucide-react";

import {
  AnswerSection,
  type SectionView,
} from "../components/briefs/AnswerSection";
import { BriefInput, type BriefMode } from "../components/briefs/BriefInput";
import { BriefTabs } from "../components/briefs/BriefTabs";
import { CheckResult } from "../components/briefs/CheckResult";
import { NewBrief } from "../components/briefs/NewBrief";
import { InlineMarkdown } from "../components/briefs/ClaimRow";
import type { CodeSpan } from "../components/code/CodePanel";
import { GlowfinMark } from "../components/GlowfinMark";
import { ConfirmDialog } from "../components/ui/Dialog";
import { Menu } from "../components/ui/Menu";
import { MeaningSearchNotice } from "../components/repos/MeaningSearchNotice";
import {
  useConversation,
  useDeleteConversation,
  useRenameConversation,
} from "../hooks/useConversations";
import { useRepo } from "../hooks/useRepos";
import { useLastError } from "../hooks/useLastError";
import { useShortcuts } from "../hooks/useShortcuts";
import {
  claimId,
  claimsOf,
  fromStored,
  fromStoredWithFailure,
  type Claim,
} from "../lib/answer";
import { api, connectionErrorMessage, isNotFound } from "../lib/api";
import type { BriefsNav, MapNav, ToursNav } from "../lib/nav";
import { indexPercent, shortSha } from "../lib/repos";
import { readPref, writePref } from "../lib/storage";
import { closeTab, openTab } from "../lib/tabs";
import type {
  CheckResult as CheckResultModel,
  FileExcerpt,
  FocusChoice,
  Repo,
  StoredMessage,
} from "../lib/types";
import {
  cn,
  copyText,
  downloadText,
  formatEta,
  slugify,
  timeAgo,
} from "../lib/utils";
import {
  useChatStreams,
  type ConversationFailure,
  type LiveTurn,
} from "../state/chatStreams";
import { useShell } from "../state/shell";

// --- Repository not ready -------------------------------------------------------------------

function ConnectionError({ error, retry }: { error: Error; retry: () => void }) {
  return (
    <div className="mx-auto flex max-w-md flex-col items-center gap-3 px-6 py-20 text-center">
      <p role="alert" className="text-text-soft">
        {connectionErrorMessage(error)}
      </p>
      <button
        type="button"
        onClick={() => retry()}
        className="btn-secondary rounded-lg"
      >
        Try again
      </button>
    </div>
  );
}

function NotReady({ repo }: { repo: Repo }) {
  const queryClient = useQueryClient();
  const reindex = useMutation({
    mutationFn: () => api.reindexRepo(repo.id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["repo", repo.id] });
      void queryClient.invalidateQueries({ queryKey: ["repos"] });
    },
  });
  if (repo.status === "error") {
    return (
      <div className="mx-auto flex max-w-lg flex-col items-center gap-3 px-6 py-16 text-center">
        <AlertTriangle size={32} className="text-danger" aria-hidden="true" />
        <h1 className="text-xl font-medium">Indexing {repo.name} failed</h1>
        <p className="break-words text-sm text-text-secondary">
          {repo.error ?? "Unknown error."}
        </p>
        <button
          type="button"
          onClick={() => reindex.mutate()}
          disabled={reindex.isPending}
          className="btn-primary mt-2 rounded-lg"
        >
          {reindex.isPending ? (
            <Loader2 size={15} className="animate-spin" />
          ) : (
            <RefreshCw size={15} />
          )}
          Try again
        </button>
        {reindex.isError && (
          <p className="text-sm text-danger">{reindex.error.message}</p>
        )}
      </div>
    );
  }
  const p = repo.progress;
  const percent = indexPercent(repo);
  const eta = formatEta(p?.eta_seconds);
  return (
    <div className="mx-auto flex w-full max-w-lg flex-col items-center gap-4 px-6 py-16 text-center">
      <GlowfinMark size={48} />
      <h1 className="text-2xl font-semibold">Indexing {repo.name}</h1>
      <p className="text-sm leading-relaxed text-text-secondary">
        Glowfin reads every file once, splits the code into functions and
        classes, and builds a search index on this computer. You can write a
        brief as soon as it's done.
      </p>
      <div className="w-full" role="status" aria-live="polite">
        <div className="mb-2 flex justify-between gap-3 text-[13px]">
          <span className="truncate text-text-soft">
            {p?.message ?? "Waiting to start"}
          </span>
          <span className="shrink-0 text-text-secondary">
            {percent !== null ? `${percent}%` : ""}
            {eta ? ` · ${eta}` : ""}
          </span>
        </div>
        <div
          className="h-1.5 overflow-hidden rounded-full bg-border-subtle"
          role="progressbar"
          aria-label="Indexing progress"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent ?? undefined}
        >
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
    </div>
  );
}

// --- The brief's header ---------------------------------------------------------------------

function BriefHeader({
  repo,
  conversationId,
  title,
  question,
  askedAt,
  commit,
}: {
  repo: Repo;
  conversationId: string | null;
  title: string | null;
  question: string;
  askedAt: string | null;
  commit: string | null;
}) {
  const navigate = useNavigate();
  const rename = useRenameConversation(repo.id);
  const remove = useDeleteConversation(repo.id);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [copied, setCopied] = useState(false);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (editing) input.current?.select();
  }, [editing]);

  // The title is the question until the brief is renamed.
  const flat = question.replace(/\s+/g, " ");
  const renamed = Boolean(
    title && !flat.startsWith(title.replace(/\s+/g, " ").slice(0, 60)),
  );
  const heading = renamed ? (title as string) : question;
  const sha = commit ? commit.slice(0, 7) : shortSha(repo);

  function save() {
    setEditing(false);
    const next = draft.trim();
    if (conversationId && next && next !== title)
      rename.mutate({ id: conversationId, title: next });
  }

  return (
    <div className="flex flex-wrap items-end gap-x-6 gap-y-4">
      <div className="min-w-0 flex-[1_1_560px]">
        <p className="mb-2 text-[13px] text-text-secondary">
          Brief
          {askedAt ? ` · asked ${timeAgo(askedAt)}` : ""}
          {sha && (
            <>
              {" "}
              · answered from commit <span className="font-mono">{sha}</span>
            </>
          )}
        </p>
        {editing ? (
          <input
            ref={input}
            value={draft}
            aria-label="Brief title"
            maxLength={200}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={save}
            onKeyDown={(e) => {
              if (e.key === "Enter") save();
              if (e.key === "Escape") {
                e.preventDefault();
                e.stopPropagation();
                setEditing(false);
              }
            }}
            className="w-full rounded-lg border border-accent-purple bg-base px-3 py-1.5 text-[26px] font-semibold text-text-primary outline-none"
          />
        ) : (
          <h1 className="text-[26px] font-semibold leading-tight [overflow-wrap:anywhere] [text-wrap:balance] sm:text-[30px]">
            {heading}
          </h1>
        )}
        {renamed && !editing && (
          <p className="mt-2 text-[15px] text-text-soft">{question}</p>
        )}
      </div>
      {conversationId && (
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={async () => {
              const text = await api.exportConversation(
                repo.id,
                conversationId,
              );
              if (await copyText(text)) {
                setCopied(true);
                setTimeout(() => setCopied(false), 1600);
              }
            }}
            className="btn-secondary min-h-[36px] rounded-lg px-3 text-[13px]"
            title="Copy the brief as Markdown, citations linked to the code"
          >
            {copied ? (
              <Check size={14} className="text-success" aria-hidden="true" />
            ) : (
              <Copy size={14} aria-hidden="true" />
            )}
            {copied ? "Copied" : "Copy as Markdown"}
          </button>
          <Menu
            items={[
              {
                label: "Rename",
                icon: <Pencil size={14} />,
                onSelect: () => {
                  setDraft(title ?? question);
                  setEditing(true);
                },
              },
              {
                label: "Download as Markdown",
                icon: <Download size={14} />,
                onSelect: () => {
                  void api
                    .exportConversation(repo.id, conversationId)
                    .then((text) =>
                      downloadText(`${slugify(title ?? question)}.md`, text),
                    );
                },
              },
              {
                label: "Delete",
                icon: <Trash2 size={14} />,
                danger: true,
                onSelect: () => setConfirming(true),
              },
            ]}
            trigger={(props) => (
              <button
                {...props}
                type="button"
                aria-label="More actions for this brief"
                className="btn-secondary min-h-[36px] rounded-lg px-2.5"
              >
                <MoreHorizontal size={16} />
              </button>
            )}
          />
          <ConfirmDialog
            open={confirming}
            title="Delete this brief?"
            body={
              <>
                <span className="font-medium text-text-primary">{heading}</span>{" "}
                and its answers will be deleted from this machine. This can't be
                undone.
              </>
            }
            confirmLabel="Delete"
            pending={remove.isPending}
            onClose={() => setConfirming(false)}
            onConfirm={() =>
              remove.mutate(conversationId, {
                onSuccess: () => {
                  setConfirming(false);
                  const next = closeTab(repo.id, conversationId);
                  navigate(next ? `/r/${repo.id}/c/${next}` : `/r/${repo.id}`);
                },
              })
            }
          />
        </div>
      )}
    </div>
  );
}

// --- One brief ------------------------------------------------------------------------------

function buildSections(
  saved: StoredMessage[],
  live: LiveTurn | undefined,
  failure: ConversationFailure | undefined,
): SectionView[] {
  const shown = live ? saved.slice(0, live.baseCount) : saved;
  const out: SectionView[] = [];
  for (const m of shown) {
    if (m.role === "user") {
      out.push({
        key: `m-${m.id}`,
        question: m.content,
        askedAt: m.created_at,
        answer: null,
        followUp: out.length > 0,
        last: false,
      });
    } else if (out.length > 0 && out[out.length - 1].answer === null) {
      out[out.length - 1].answer = fromStored(m);
    }
  }
  if (live) {
    if (live.regenerate && out.length > 0) {
      out[out.length - 1].answer = live.answer;
    } else {
      out.push({
        key: `live-${live.id}`,
        question: live.question,
        askedAt: new Date().toISOString(),
        answer: live.answer,
        followUp: out.length > 0,
        last: false,
      });
    }
  }
  const lastSaved = saved[saved.length - 1];
  if (
    !live &&
    failure &&
    lastSaved?.role === "assistant" &&
    out.length > 0
  ) {
    out[out.length - 1].answer = fromStoredWithFailure(lastSaved, failure);
  }
  if (out.length > 0) out[out.length - 1].last = true;
  return out;
}

function BriefView({
  repo,
  conversationId,
  live,
  onRestart,
}: {
  repo: Repo;
  conversationId: string | null;
  live: LiveTurn | undefined;
  /** Ask a new brief's question again (it failed before the server saved it). */
  onRestart: (
    question: string,
    deep: boolean,
    focus: FocusChoice | null,
  ) => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const conversation = useConversation(repo.id, conversationId ?? undefined);
  const conversationError = useLastError(
    conversation,
    JSON.stringify([repo.id, conversationId]),
  );
  const { start, stop, failures } = useChatStreams();
  const { openDrawer, drawer } = useShell();
  const [active, setActive] = useState<string | null>(null);
  const [mode, setMode] = useState<BriefMode>("ask");
  const [focus, setFocus] = useState<FocusChoice | null>(null);
  const [deep, setDeepState] = useState<boolean>(() => readPref("deep", false));
  const [check, setCheck] = useState<{
    statement: string;
    result: CheckResultModel;
  } | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const stick = useRef(true);

  const runCheck = useMutation({
    mutationFn: (statement: string) => api.check(repo.id, statement),
    onSuccess: (result, statement) => setCheck({ statement, result }),
  });

  const saved = useMemo(
    () => conversation.data?.messages ?? [],
    [conversation.data],
  );
  const failure = conversationId
    ? failures[repo.id]?.[conversationId]
    : undefined;
  const sections = useMemo(
    () => buildSections(saved, live, failure),
    [saved, live, failure],
  );
  const claims = useMemo(
    () =>
      sections.map((s) =>
        s.answer
          ? claimsOf(s.answer.content, s.answer.citations, s.answer.grounding)
          : [],
      ),
    [sections],
  );
  const streaming = Boolean(live?.answer.streaming);
  const order = useMemo(
    () => claims.flatMap((list, i) => list.map((c) => claimId(i, c.n))),
    [claims],
  );

  // The last claim to arrive is the one being read, until the reader moves.
  const lastId = order[order.length - 1] ?? null;
  useEffect(() => {
    if (streaming && lastId) setActive(lastId);
  }, [streaming, lastId]);
  useEffect(() => {
    if (!streaming && active === null && order.length > 0) setActive(order[0]);
  }, [streaming, active, order]);

  // Follow the answer as it streams in, unless the reader scrolled away.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && stick.current && streaming) el.scrollTop = el.scrollHeight;
  }, [streaming, live?.answer.content, live?.answer.steps.length]);

  const setDeep = (value: boolean) => {
    setDeepState(value);
    writePref("deep", value);
  };

  const ask = useCallback(
    (text: string) => {
      stick.current = true;
      start({
        repoId: repo.id,
        conversationId,
        question: text,
        deep,
        baseCount: saved.length,
        focus: focus ? { file: focus.file, line: focus.line } : null,
      });
      setFocus(null);
    },
    [start, repo.id, conversationId, deep, saved.length, focus],
  );

  const regenerate = useCallback(
    (withDeep?: boolean) => {
      const useDeep = withDeep ?? deep;
      if (!conversationId) {
        if (live)
          onRestart(
            live.question,
            useDeep,
            live.focus ? { ...live.focus, label: live.focus.file } : null,
          );
        return;
      }
      const last = saved[saved.length - 1];
      const question = [...saved].reverse().find((m) => m.role === "user");
      if (!question) return;
      stick.current = true;
      start({
        repoId: repo.id,
        conversationId,
        question: question.content,
        deep: useDeep,
        regenerate: true,
        originalMessageId: last?.role === "assistant" ? last.id : undefined,
        baseCount: last?.role === "assistant" ? saved.length - 1 : saved.length,
      });
    },
    [conversationId, deep, live, onRestart, repo.id, saved, start],
  );

  const expand = useCallback(
    (sectionIndex: number) =>
      (claim: Claim, citeIndex: number, list: Claim[]) => {
        const spans: CodeSpan[] = [];
        const seen = new Set<string>();
        for (const c of list)
          for (const cite of c.cites)
            if (!seen.has(cite.key)) {
              seen.add(cite.key);
              spans.push({
                key: cite.key,
                file: cite.file,
                start: cite.start,
                end: cite.end,
                symbol: cite.symbol,
              });
            }
        const index = spans.findIndex(
          (s) => s.key === claim.cites[citeIndex]?.key,
        );
        openDrawer({
          source: `brief-${sectionIndex}`,
          spans,
          index: Math.max(0, index),
          noun: "Citation",
          note: (span) => {
            const citing = list.filter((c) =>
              c.cites.some((x) => x.key === span.key),
            );
            if (citing.length === 0) return null;
            return (
              <div className="flex flex-col gap-2 rounded-[10px] border border-border-subtle bg-void p-3 text-[13px] leading-relaxed">
                <p className="text-xs text-text-secondary">
                  {citing.length === 1
                    ? "Cited for"
                    : `Cited for ${citing.length} claims`}
                </p>
                {citing.map((c) => (
                  <p key={c.n} className="flex gap-2 text-text-soft">
                    <span className="font-display text-lure">{c.n}</span>
                    <span>
                      <InlineMarkdown text={c.text} />
                    </span>
                  </p>
                ))}
              </div>
            );
          },
        });
      },
    [openDrawer],
  );

  const findClaim = (id: string | null) => {
    if (!id) return null;
    const m = /^claim-(\d+)-(\d+)$/.exec(id);
    if (!m) return null;
    const si = Number(m[1]);
    const claim = claims[si]?.find((c) => c.n === Number(m[2]));
    return claim ? { si, claim } : null;
  };

  const move = (step: number) => {
    if (order.length === 0) return false;
    const at = active ? order.indexOf(active) : -1;
    const next = order[Math.min(order.length - 1, Math.max(0, at + step))];
    setActive(next);
    stick.current = false;
    document
      .getElementById(next)
      ?.scrollIntoView({ block: "center", behavior: "smooth" });
  };

  useShortcuts([
    { keys: "j", handler: () => move(1) },
    { keys: "k", handler: () => move(-1) },
    {
      keys: "o",
      handler: () => {
        const hit = findClaim(active);
        if (!hit || hit.claim.cites.length === 0) return false;
        expand(hit.si)(hit.claim, 0, claims[hit.si]);
      },
    },
    {
      keys: "e",
      handler: () => {
        const hit = findClaim(active);
        const cite = hit?.claim.cites[0];
        if (!cite) return false;
        const data = queryClient.getQueryData<FileExcerpt>([
          "excerpt",
          repo.id,
          cite.file,
          cite.start,
          cite.end,
          1,
        ]);
        if (!data?.links.editor) return false;
        window.location.href = data.links.editor;
      },
    },
    {
      keys: "/",
      handler: () => document.getElementById("follow-up")?.focus(),
    },
    {
      keys: "escape",
      inFields: true,
      handler: () => {
        if (drawer || !live?.answer.streaming) return false;
        stop(live.id);
      },
    },
  ]);

  if (conversationId && conversationError && !live) {
    if (!isNotFound(conversationError))
      return <ConnectionError error={conversationError} retry={conversation.refetch} />;
    return (
      <div className="mx-auto flex max-w-md flex-col items-center gap-3 px-6 py-20 text-center">
        <p className="text-text-soft">This brief doesn't exist any more.</p>
        <Link to={`/r/${repo.id}`} className="btn-secondary rounded-lg">
          Start a new brief
        </Link>
      </div>
    );
  }
  if (sections.length === 0) {
    return (
      <div className="flex justify-center py-16">
        <Loader2
          size={20}
          className="animate-spin text-text-secondary"
          aria-label="Loading the brief"
        />
      </div>
    );
  }

  const first = sections[0];
  const lastAnswer = sections[sections.length - 1].answer;
  const lastClaims = claims[claims.length - 1] ?? [];
  const symbolCite = lastClaims.flatMap((c) => c.cites).find((c) => c.symbol);

  return (
    <div
      ref={scroller}
      onScroll={(e) => {
        const el = e.currentTarget;
        stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
      }}
      className="min-h-0 flex-1 overflow-y-auto"
    >
      <article className="mx-auto flex w-full max-w-[1240px] flex-col gap-6 px-4 pb-16 pt-7 sm:px-6">
        <BriefHeader
          repo={repo}
          conversationId={conversationId}
          title={conversation.data?.title ?? null}
          question={first.question}
          askedAt={first.askedAt}
          commit={first.answer?.commit ?? null}
        />

        {sections.map((section, i) => (
          <AnswerSection
            key={section.key}
            repo={repo}
            conversationId={conversationId}
            section={section}
            claims={claims[i]}
            index={i}
            activeClaim={active}
            onActivate={setActive}
            onExpand={expand(i)}
            onStop={live && section.last ? () => stop(live.id) : undefined}
            onRegenerate={section.last && !streaming ? regenerate : undefined}
          />
        ))}

        {check && (
          <CheckResult
            repoId={repo.id}
            statement={check.statement}
            result={check.result}
            onClose={() => setCheck(null)}
          />
        )}
        {runCheck.isError && (
          <p
            role="alert"
            className="rounded-[10px] border border-danger/30 bg-danger/5 px-4 py-3 text-sm"
          >
            {runCheck.error.message}
          </p>
        )}

        <div className="mt-4">
          <BriefInput
            id="follow-up"
            repoId={repo.id}
            repoName={repo.name}
            variant="followup"
            modes={["ask", "check"]}
            mode={mode}
            onMode={(m) => {
              setMode(m);
              setCheck(null);
            }}
            onSend={(text, m) => {
              if (m === "check") {
                setCheck(null);
                runCheck.mutate(text);
              } else ask(text);
            }}
            onStop={live ? () => stop(live.id) : undefined}
            streaming={streaming}
            working={runCheck.isPending}
            deep={deep}
            onDeep={setDeep}
            focus={focus}
            onFocus={setFocus}
            extras={
              !streaming && lastAnswer && !lastAnswer.error ? (
                <div className="flex flex-wrap gap-2 text-[13px]">
                  {symbolCite?.symbol && (
                    <button
                      type="button"
                      onClick={() =>
                        navigate(`/r/${repo.id}/map`, {
                          state: {
                            calls: {
                              file: symbolCite.file,
                              line: symbolCite.start,
                              label: symbolCite.symbol as string,
                            },
                          } satisfies MapNav,
                        })
                      }
                      className="btn-secondary min-h-[32px] rounded-lg px-3 text-[13px]"
                    >
                      Call flow of{" "}
                      <code className="font-mono">{symbolCite.symbol}</code>
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() =>
                      navigate(`/r/${repo.id}/tours`, {
                        state: { topic: first.question } satisfies ToursNav,
                      })
                    }
                    className="btn-secondary min-h-[32px] rounded-lg px-3 text-[13px]"
                  >
                    Tour this in reading order
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setMode("check");
                      document.getElementById("follow-up")?.focus();
                    }}
                    className="btn-secondary min-h-[32px] rounded-lg px-3 text-[13px]"
                  >
                    Check a statement about this
                  </button>
                </div>
              ) : null
            }
          />
        </div>
      </article>
    </div>
  );
}

// --- The page -------------------------------------------------------------------------------

export function BriefsPage() {
  const { repoId } = useParams<{ repoId: string }>();
  return <Briefs key={repoId} repoId={repoId as string} />;
}

function Briefs({ repoId }: { repoId: string }) {
  const { conversationId } = useParams<{ conversationId?: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const nav = (location.state ?? null) as BriefsNav | null;
  const repoQuery = useRepo(repoId);
  const repoError = useLastError(repoQuery, JSON.stringify([repoId]));
  const repo = repoQuery.data;
  const { turns, start } = useChatStreams();
  const [startedId, setStartedId] = useState<string | null>(nav?.turn ?? null);

  useEffect(() => {
    if (nav?.turn) setStartedId(nav.turn);
  }, [nav?.turn]);

  const started = turns.find((t) => t.id === startedId);
  const live: LiveTurn | undefined = conversationId
    ? turns.find((t) => t.conversationId === conversationId)
    : started && !started.conversationId
      ? started
      : undefined;

  // A new brief gets its id from the server's first event: move to its address and tab.
  useEffect(() => {
    if (!conversationId && started?.conversationId) {
      openTab(repoId, started.conversationId);
      navigate(`/r/${repoId}/c/${started.conversationId}`, { replace: true });
      setStartedId(null);
    }
  }, [conversationId, started?.conversationId, navigate, repoId]);

  useEffect(() => {
    if (conversationId) openTab(repoId, conversationId);
  }, [repoId, conversationId]);

  const ask = (question: string, deep: boolean, focus: FocusChoice | null) => {
    const id = start({
      repoId,
      conversationId: null,
      question,
      deep,
      baseCount: 0,
      focus: focus ? { file: focus.file, line: focus.line } : null,
    });
    setStartedId(id);
  };

  if (repoError) {
    if (!isNotFound(repoError))
      return <ConnectionError error={repoError} retry={repoQuery.refetch} />;
    return (
      <div className="mx-auto flex max-w-md flex-col items-center gap-3 px-6 py-20 text-center">
        <FolderGit2
          size={32}
          className="text-text-secondary"
          aria-hidden="true"
        />
        <h1 className="text-xl font-medium">
          This repository isn't in Glowfin
        </h1>
        <p className="text-sm text-text-secondary">It may have been removed.</p>
        <Link to="/repos" className="btn-secondary mt-2 rounded-lg">
          See your repositories
        </Link>
      </div>
    );
  }
  if (!repo) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Loader2
          size={22}
          className="animate-spin text-text-secondary"
          aria-label="Loading"
        />
      </div>
    );
  }
  if (repo.status !== "ready") {
    return (
      <div className="min-h-0 flex-1 overflow-y-auto">
        <NotReady repo={repo} />
      </div>
    );
  }

  const pendingTitle =
    !conversationId && live
      ? live.question.replace(/\s+/g, " ").slice(0, 80)
      : null;

  return (
    <>
      <BriefTabs
        repoId={repoId}
        activeId={conversationId ?? null}
        pendingTitle={pendingTitle}
      />
      <MeaningSearchNotice repo={repo} />
      {conversationId || live ? (
        <BriefView
          key={conversationId ?? live?.id}
          repo={repo}
          conversationId={conversationId ?? null}
          live={live}
          onRestart={ask}
        />
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto">
          <NewBrief
            repo={repo}
            onAsk={ask}
            initialCheck={nav?.check}
            initialFocus={nav?.focus}
          />
        </div>
      )}
    </>
  );
}
