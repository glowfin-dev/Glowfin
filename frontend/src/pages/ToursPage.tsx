// Tours: name a feature and get a reading path through the code behind it, stop by stop, each
// stop's note beside its code with every sentence checked against the lines it cites. Tours are
// cached, so opening one again costs no tokens. Downloads as a VS Code CodeTour or Markdown.

import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Download, Loader2, Route, Square, X } from "lucide-react";

import { CodeFigure } from "../components/code/CodeFigure";
import { NoteText } from "../components/explore/NoteText";
import { useRepo } from "../hooks/useRepos";
import { USAGE_KEY } from "../hooks/useSettings";
import { useShortcuts } from "../hooks/useShortcuts";
import { streamSSE } from "../hooks/useSSE";
import { CITATION_RE, decodeCitationPath, formatTokens } from "../lib/answer";
import { endpoints, errorMessage } from "../lib/api";
import type { ToursNav } from "../lib/nav";
import { readPref, writePref } from "../lib/storage";
import type { Tour, TourStep, Usage } from "../lib/types";
import { cn, downloadText, slugify } from "../lib/utils";

interface TourRun {
  topic: string;
  status: string;
  running: boolean;
  tour: Tour | null;
  error: string | null;
  notices: string[];
  usage: Usage | null;
}

/** The lines a stop's note cites (else the head of the definition). */
function stopRange(step: TourStep): { start: number; end: number } {
  const ranges = [...step.note.matchAll(CITATION_RE)]
    .filter((m) => decodeCitationPath(m[1]) === step.file)
    .map((m) => [Number(m[2]), Number(m[3] ?? m[2])]);
  if (ranges.length > 0)
    return {
      start: Math.min(...ranges.map((r) => r[0])),
      end: Math.max(...ranges.map((r) => r[1])),
    };
  return { start: step.start, end: Math.min(step.end, step.start + 11) };
}

function recentKey(repoId: string) {
  return `tours:${repoId}`;
}

export function ToursPage() {
  const { repoId } = useParams<{ repoId: string }>();
  return <Tours key={repoId} repoId={repoId as string} />;
}

function Tours({ repoId }: { repoId: string }) {
  const location = useLocation();
  const nav = (location.state ?? null) as ToursNav | null;
  const queryClient = useQueryClient();
  const { data: repo } = useRepo(repoId);
  const [topic, setTopic] = useState("");
  const [run, setRun] = useState<TourRun | null>(null);
  const [active, setActive] = useState(0);
  const [cited, setCited] = useState<{
    index: number;
    start: number;
    end: number;
  } | null>(null);
  const [recent, setRecent] = useState<string[]>(() =>
    readPref(recentKey(repoId), []),
  );
  const abort = useRef<AbortController | null>(null);

  const remember = useCallback(
    (t: string) => {
      setRecent((list) => {
        const next = [t, ...list.filter((x) => x !== t)].slice(0, 8);
        writePref(recentKey(repoId), next);
        return next;
      });
    },
    [repoId],
  );

  const startTour = useCallback(
    (name: string) => {
      abort.current?.abort();
      const controller = new AbortController();
      abort.current = controller;
      setActive(0);
      setCited(null);
      setRun({
        topic: name,
        status: "Searching the code",
        running: true,
        tour: null,
        error: null,
        notices: [],
        usage: null,
      });
      const update = (change: (r: TourRun) => TourRun) =>
        setRun((r) => (r && abort.current === controller ? change(r) : r));
      streamSSE(endpoints.tour(repoId), {
        method: "POST",
        body: { topic: name },
        signal: controller.signal,
        onEvent: ({ event, data }) => {
          const d = data as Record<string, unknown>;
          if (event === "status")
            update((r) => ({ ...r, status: String(d.message ?? r.status) }));
          else if (event === "notice")
            update((r) => ({
              ...r,
              notices: [...r.notices, String(d.message)],
            }));
          else if (event === "usage")
            update((r) => ({ ...r, usage: d as unknown as Usage }));
          else if (event === "error")
            update((r) => ({ ...r, error: String(d.message) }));
          else if (event === "tour") {
            update((r) => ({ ...r, tour: d as unknown as Tour }));
            remember(name);
          }
        },
      })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          const text = error instanceof Error ? error.message : String(error);
          update((r) => ({
            ...r,
            error: errorMessage(text, "The tour couldn't be made."),
          }));
        })
        .finally(() => {
          update((r) => ({ ...r, running: false }));
          void queryClient.invalidateQueries({ queryKey: USAGE_KEY });
        });
    },
    [repoId, queryClient, remember],
  );

  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    if (nav?.topic) {
      setTopic("");
      startTour(nav.topic);
    }
  }, [nav?.topic, startTour]);

  const tour = run?.tour ?? null;
  const go = (i: number) => {
    if (!tour) return false;
    const next = Math.max(0, Math.min(tour.steps.length - 1, i));
    setActive(next);
    setCited(null);
    document
      .getElementById(`stop-${next}`)
      ?.scrollIntoView({ block: "center", behavior: "smooth" });
  };
  useShortcuts([
    { keys: "j", handler: () => go(active + 1) },
    { keys: "k", handler: () => go(active - 1) },
  ]);

  const sentences = tour?.steps.flatMap((s) => s.checks) ?? [];
  const verified = sentences.filter((c) => c.label === "verified").length;
  const name = run ? slugify(run.topic) || "tour" : "tour";

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[1240px] flex-col gap-6 px-4 pb-16 pt-8 sm:px-6">
        <header className="max-w-[72ch]">
          <p className="mb-2 text-[13px] text-text-secondary">Tours</p>
          <h1 className="text-[28px] font-semibold leading-tight">
            Walk through a feature in reading order
          </h1>
          <p className="mt-3 text-[15px] leading-relaxed text-text-soft">
            Name a feature or a flow. Glowfin finds the code behind it and lays
            out the stops to read, each with a short note checked against its
            lines.
          </p>
        </header>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            const t = topic.trim();
            if (t && !run?.running) {
              startTour(t);
              setTopic("");
            }
          }}
          className="flex max-w-[820px] flex-wrap gap-2"
        >
          <label htmlFor="tour-topic" className="sr-only">
            Feature to tour
          </label>
          <input
            id="tour-topic"
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            placeholder={`e.g. how ${repo?.name ?? "this project"} handles a request from start to finish`}
            maxLength={500}
            autoFocus={!nav?.topic}
            className="min-h-[44px] min-w-0 flex-[1_1_320px] rounded-[10px] border border-border-default bg-void px-3.5 text-[15px] text-text-primary outline-none placeholder:text-text-muted focus:border-accent-purple/80"
          />
          {run?.running ? (
            <button
              type="button"
              onClick={() => {
                abort.current?.abort();
                abort.current = null;
                setRun((r) => (r ? { ...r, running: false } : r));
              }}
              className="btn-secondary min-h-[44px] rounded-[10px]"
            >
              <Square size={12} fill="currentColor" aria-hidden="true" /> Stop
            </button>
          ) : (
            <button
              type="submit"
              disabled={!topic.trim()}
              className="btn-primary min-h-[44px] rounded-[10px]"
            >
              Start the tour <ArrowRight size={15} aria-hidden="true" />
            </button>
          )}
        </form>

        {recent.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 text-[13px]">
            <span className="text-text-secondary">Recent:</span>
            {recent.map((t) => (
              <button
                key={t}
                type="button"
                onClick={() => startTour(t)}
                disabled={run?.running}
                className={cn(
                  "max-w-[22rem] truncate rounded-lg border px-2.5 py-1 transition-colors disabled:opacity-50",
                  run?.topic === t
                    ? "border-lure/60 text-text-primary"
                    : "border-border-subtle text-text-soft hover:border-border-strong hover:text-text-primary",
                )}
              >
                {t}
              </button>
            ))}
          </div>
        )}

        {!run && recent.length === 0 && (
          <div className="mt-6 flex max-w-[620px] items-start gap-4 rounded-[10px] border border-dashed border-border-default p-5 text-sm leading-relaxed text-text-secondary">
            <Route
              size={20}
              className="mt-0.5 shrink-0 text-accent-purple"
              aria-hidden="true"
            />
            <p>
              A tour costs one model call and is saved, so opening it again is
              instant. Download it as a CodeTour file to walk through it in VS
              Code, or as Markdown for a pull request or onboarding doc.
            </p>
          </div>
        )}

        {run && (
          <section
            aria-label={`Tour: ${run.topic}`}
            className="mt-2 flex flex-col gap-5"
          >
            <div className="flex flex-wrap items-end gap-x-6 gap-y-3 border-t border-border-subtle pt-6">
              <div className="min-w-0 flex-[1_1_480px]">
                <p className="mb-1.5 text-[13px] text-text-secondary">Tour</p>
                <h2 className="text-[24px] font-semibold leading-snug [text-wrap:balance]">
                  {run.topic}
                </h2>
              </div>
              {tour && (
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() =>
                      downloadText(
                        `${name}.tour`,
                        `${JSON.stringify(tour.codetour, null, 2)}\n`,
                        "application/json",
                      )
                    }
                    className="btn-secondary min-h-[36px] rounded-lg px-3 text-[13px]"
                    title="A tour file for VS Code's CodeTour extension: put it in the repository's .tours folder"
                  >
                    <Download size={14} aria-hidden="true" /> CodeTour
                  </button>
                  <button
                    type="button"
                    onClick={() => downloadText(`${name}.md`, tour.markdown)}
                    className="btn-secondary min-h-[36px] rounded-lg px-3 text-[13px]"
                    title="The tour as Markdown, with links to the code"
                  >
                    <Download size={14} aria-hidden="true" /> Markdown
                  </button>
                  <button
                    type="button"
                    onClick={() => setRun(null)}
                    aria-label="Close the tour"
                    className="btn-secondary min-h-[36px] rounded-lg px-2.5"
                  >
                    <X size={15} />
                  </button>
                </div>
              )}
            </div>

            <div
              className="flex flex-wrap items-center gap-x-7 gap-y-2 rounded-[10px] border border-border-subtle bg-base px-4 py-3 text-[13px] text-text-soft"
              role="status"
              aria-live="polite"
            >
              {run.running ? (
                <span className="flex items-center gap-2">
                  <Loader2
                    size={14}
                    className="animate-spin text-accent-purple"
                  />
                  {run.status}
                </span>
              ) : tour ? (
                <>
                  <span>
                    {tour.steps.length} stop{tour.steps.length === 1 ? "" : "s"}{" "}
                    in reading order
                  </span>
                  {tour.written ? (
                    <span>
                      <span
                        className={
                          verified === sentences.length
                            ? "text-success"
                            : "text-warning"
                        }
                        aria-hidden="true"
                      >
                        ●
                      </span>{" "}
                      {sentences.length > 0
                        ? `${verified} of ${sentences.length} note sentences verified`
                        : "No note could be verified against the code"}
                    </span>
                  ) : (
                    <span className="text-text-secondary">
                      The reading path, without notes
                    </span>
                  )}
                  {tour.dropped > 0 && (
                    <span className="text-text-secondary">
                      {tour.dropped} sentence{tour.dropped === 1 ? "" : "s"} set
                      aside
                    </span>
                  )}
                  {run.usage && (
                    <span className="text-text-secondary">
                      {run.usage.cached_answer
                        ? "Saved tour, no tokens"
                        : `${formatTokens(run.usage.prompt_tokens + run.usage.completion_tokens)} tokens`}
                    </span>
                  )}
                </>
              ) : null}
            </div>

            {run.error && (
              <p
                role="alert"
                className="rounded-[10px] border border-danger/30 bg-danger/5 px-4 py-3 text-sm"
              >
                {run.error}
              </p>
            )}
            {run.notices.map((n) => (
              <p
                key={n}
                className="rounded-[10px] border border-warning/30 bg-warning/5 px-4 py-3 text-sm text-text-soft"
              >
                {n}
              </p>
            ))}

            {tour?.overview && (
              <p className="max-w-[80ch] text-[16px] leading-[1.7] text-text-soft">
                <NoteText
                  text={tour.overview}
                  onCite={(file, start, end) => {
                    const i = tour.steps.findIndex(
                      (s) =>
                        s.file === file && s.start <= start && start <= s.end,
                    );
                    if (i >= 0) {
                      go(i);
                      setCited({ index: i, start, end });
                    }
                  }}
                />
              </p>
            )}

            {tour && tour.steps.length > 0 && (
              <>
                <div
                  aria-hidden="true"
                  className="hidden grid-cols-[minmax(0,5fr)_minmax(0,7fr)] gap-x-8 text-[13px] text-text-secondary lg:grid"
                >
                  <span className="border-b border-border-subtle pb-2">
                    Stop
                  </span>
                  <span className="border-b border-border-subtle pb-2">
                    The code
                  </span>
                </div>
                <ol className="flex flex-col gap-8">
                  {tour.steps.map((step, i) => {
                    const range =
                      cited && cited.index === i ? cited : stopRange(step);
                    const on = active === i;
                    return (
                      <li
                        key={`${step.file}:${step.start}`}
                        id={`stop-${i}`}
                        onMouseEnter={() => setActive(i)}
                        className="animate-claim grid scroll-mt-24 grid-cols-1 items-start gap-x-8 gap-y-3 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]"
                      >
                        <div className="flex gap-3.5">
                          <span
                            aria-hidden="true"
                            className={cn(
                              "w-6 flex-none text-right font-display text-[26px] leading-[1.1] transition-colors",
                              on ? "text-lure" : "text-[#6e7681]",
                            )}
                          >
                            {i + 1}
                          </span>
                          <div className="flex min-w-0 flex-col gap-2">
                            <p className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                              <code className="break-all font-mono text-[14px] font-medium text-text-primary">
                                {step.symbol}
                              </code>
                              <span className="text-xs text-text-secondary">
                                {step.kind}
                              </span>
                            </p>
                            {step.note ? (
                              <p className="text-[15px] leading-[1.65] text-text-soft">
                                <NoteText
                                  text={step.note}
                                  onCite={(_, start, end) => {
                                    setActive(i);
                                    setCited({ index: i, start, end });
                                  }}
                                />
                              </p>
                            ) : step.summary ? (
                              <p className="text-[14px] italic leading-relaxed text-text-secondary">
                                {step.summary}
                              </p>
                            ) : tour.written ? (
                              <p className="text-[13px] text-text-secondary">
                                No note could be verified for this stop: read
                                the code.
                              </p>
                            ) : null}
                            {step.checks.length > 0 && (
                              <span
                                className={cn(
                                  "text-xs",
                                  step.checks.every(
                                    (c) => c.label === "verified",
                                  )
                                    ? "text-[#7ee2a0]"
                                    : "text-[#f0b860]",
                                )}
                              >
                                {step.checks.every(
                                  (c) => c.label === "verified",
                                )
                                  ? "Verified"
                                  : "Partly supported: read the code"}
                              </span>
                            )}
                          </div>
                        </div>
                        <CodeFigure
                          repoId={repoId}
                          file={step.file}
                          start={range.start}
                          end={range.end}
                          symbol={step.symbol}
                          tone={on ? "active" : "idle"}
                        />
                      </li>
                    );
                  })}
                </ol>
              </>
            )}
          </section>
        )}
      </div>
    </div>
  );
}
