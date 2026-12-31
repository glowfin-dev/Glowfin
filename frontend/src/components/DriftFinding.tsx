// One drift finding, laid out like a claim of a brief: what the docs say on the left (where, the
// verdict and how sure it is, why, and the fix when there is one), and on the right what settles
// it: the code as it is now, or, for a name the code dropped, the commit that removed it and the
// lines it was on just before.

import { useState } from "react";
import {
  Check,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  GitCommitHorizontal,
  Loader2,
} from "lucide-react";

import type {
  DriftEvidence,
  DriftFinding as DriftFindingModel,
  DriftKind,
  DriftLineEdit,
  DriftStatus,
} from "../lib/types";
import { CONFIDENCE } from "../lib/drift";
import { cn } from "../lib/utils";
import { InlineMarkdown } from "./briefs/ClaimRow";
import { CodeFigure } from "./code/CodeFigure";

const STATUS: Record<DriftStatus, { label: string; className: string }> = {
  contradicted: {
    label: "Contradicted by the code",
    className: "text-[#ff9b94]",
  },
  stale: { label: "Out of date", className: "text-[#ff9b94]" },
  not_found: { label: "Not settled", className: "text-[#f0b860]" },
  supported: { label: "Supported", className: "text-[#7ee2a0]" },
};

const KIND: Record<DriftKind, string> = {
  reference: "name check, no LLM",
  value: "value check, no LLM",
  claim: "checked by the LLM",
};

/** A Markdown table row (`| a | b |`) reads better as its cells. */
function statementText(text: string): string {
  const trimmed = text.trim();
  if (!trimmed.startsWith("|")) return text;
  return trimmed
    .replace(/^\||\|$/g, "")
    .split("|")
    .map((cell) => cell.trim())
    .filter(Boolean)
    .join("  ·  ");
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        });
      }}
      aria-label={copied ? "Copied" : label}
      title={copied ? "Copied" : label}
      className="inline-flex h-7 w-7 items-center justify-center rounded-md text-text-secondary transition-colors hover:bg-muted hover:text-text-primary"
    >
      {copied ? (
        <Check size={13} className="text-success" />
      ) : (
        <Copy size={13} />
      )}
    </button>
  );
}

/** ``text`` with each occurrence of ``name`` marked. */
function Marked({
  text,
  name,
  active,
}: {
  text: string;
  name: string;
  active: boolean;
}) {
  if (!name) return <>{text}</>;
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const parts = text.split(new RegExp(`(${escaped})`, "gi"));
  return (
    <>
      {parts.map((part, i) =>
        i % 2 === 1 ? (
          <mark
            key={i}
            className={cn(
              "rounded-[3px] px-0.5 text-inherit",
              active ? "bg-lure/25" : "bg-accent-purple/25",
            )}
          >
            {part}
          </mark>
        ) : (
          <span key={i}>{part}</span>
        ),
      )}
    </>
  );
}

/** The bare name a finding is about: `--resource-name` -> `resource-name`,
 * `cmd.InitDefaultCompletionCmd()` -> `InitDefaultCompletionCmd`. */
function bareName(finding: DriftFindingModel): string {
  const subject = (finding.subject ?? "")
    .replace(/^-+/, "")
    .replace(/\(\)$/, "");
  if (subject.includes("/")) return subject; // a path
  return subject.split(/\.|::|#/).pop() ?? subject;
}

/** The reason without the commit details the evidence card beside it already shows. */
function headline(reason: string): string {
  let cut = reason.search(/; it was removed in /);
  if (cut < 0)
    cut = reason.search(/ in (?:[0-9a-f]{9} \(\d{4}-|uncommitted changes\.$)/);
  return cut > 0 ? `${reason.slice(0, cut)}.` : reason;
}

/** What the evidence card says when no lines of the old code are shown. */
function goneNote(finding: DriftFindingModel, evidence: DriftEvidence): string {
  if (evidence.mention === "anchor") {
    const page = evidence.target ? `of ${evidence.target}` : "of the page";
    if (evidence.heading && evidence.new_heading) {
      return `The heading “${evidence.heading}” ${page} is now “${evidence.new_heading}”.`;
    }
    return evidence.heading
      ? `The heading “${evidence.heading}” isn't ${page} any more.`
      : "The heading the link pointed at isn't on the page any more.";
  }
  if (evidence.mention === "link" && evidence.moved_to) {
    return `It is at ${evidence.moved_to} now; the commit above moved it.`;
  }
  return finding.suggestion
    ? "The file isn't in the repository any more; the commit above moved it."
    : "The file isn't in the repository any more.";
}

function formatDate(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const date = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

/** Where a removed name was, and the commit that removed it. */
function RemovalFigure({
  finding,
  evidence,
  commitHref,
  active,
}: {
  finding: DriftFindingModel;
  evidence: DriftEvidence;
  commitHref: string | null;
  active: boolean;
}) {
  const before = evidence.before ?? [];
  const name = bareName(finding);
  const sha = evidence.commit ? evidence.commit.slice(0, 9) : null;
  const date = formatDate(evidence.date);
  return (
    <figure
      aria-label={sha ? `Removed in commit ${sha}` : "Where the name was"}
      className={cn(
        "m-0 min-w-0 overflow-hidden rounded-[10px] border bg-base transition-colors duration-150",
        active ? "border-lure/80" : "border-border-subtle",
      )}
    >
      {sha && (
        <figcaption className="flex items-start gap-2.5 border-b border-border-subtle px-3 py-2.5">
          <GitCommitHorizontal
            size={15}
            className="mt-0.5 shrink-0 text-text-secondary"
            aria-hidden="true"
          />
          <div className="min-w-0 flex-1">
            <p className="text-[13px] leading-snug text-text-primary [overflow-wrap:anywhere]">
              {evidence.subject || "Removed"}
            </p>
            <p className="mt-0.5 font-mono text-xs text-text-secondary">
              {sha}
              {date ? ` · ${date}` : ""}
            </p>
          </div>
          {commitHref && (
            <a
              href={commitHref}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex min-h-[28px] shrink-0 items-center gap-1.5 rounded-md px-2 text-[12px] text-link hover:bg-muted hover:text-[#ddd6fe]"
              title="Open the commit that removed it"
            >
              <ExternalLink size={13} aria-hidden="true" />
              Commit
            </a>
          )}
        </figcaption>
      )}
      {before.length > 0 ? (
        <div className="py-1.5">
          <p className="px-3 pb-1 pt-0.5 text-[11px] uppercase tracking-[0.06em] text-text-secondary">
            Where it was, just before
          </p>
          <ul className="m-0 list-none p-0">
            {before.map(([path, line, text]) => (
              <li
                key={`${path}:${line}`}
                className="px-3 py-1 font-mono text-[12.5px] leading-[1.65]"
              >
                <span className="block break-all text-xs text-text-secondary">
                  {path}:{line}
                </span>
                <code className="block overflow-x-auto whitespace-pre text-text-soft">
                  <Marked text={text} name={name} active={active} />
                </code>
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <p className="px-3 py-2.5 text-[13px] leading-relaxed text-text-secondary [overflow-wrap:anywhere]">
          {goneNote(finding, evidence)}
        </p>
      )}
      {evidence.defined === false && (
        <p className="border-t border-border-subtle px-3 py-2 text-xs leading-relaxed text-text-secondary">
          The project only used this name; it may come from a library the docs
          describe.
        </p>
      )}
    </figure>
  );
}

/** Where two versions of a line differ: [same prefix, changed part, same suffix]. */
function splitChange(line: string, other: string): [string, string, string] {
  let start = 0;
  while (
    start < line.length &&
    start < other.length &&
    line[start] === other[start]
  ) {
    start += 1;
  }
  let end = 0;
  while (
    end < line.length - start &&
    end < other.length - start &&
    line[line.length - 1 - end] === other[other.length - 1 - end]
  ) {
    end += 1;
  }
  return [
    line.slice(0, start),
    line.slice(start, line.length - end),
    line.slice(line.length - end),
  ];
}

function EditLine({
  sign,
  text,
  other,
}: {
  sign: "-" | "+";
  text: string;
  other: string;
}) {
  const [head, changed, tail] = splitChange(text, other);
  const removed = sign === "-";
  return (
    <div
      className={cn(
        "flex gap-2 px-3 py-0.5",
        removed ? "bg-[#ff9b94]/[0.06]" : "bg-[#7ee2a0]/[0.06]",
      )}
    >
      <span
        aria-hidden="true"
        className={cn(
          "select-none",
          removed ? "text-[#ff9b94]" : "text-[#7ee2a0]",
        )}
      >
        {sign}
      </span>
      <span className="sr-only">{removed ? "Now: " : "Fixed: "}</span>
      <code className="min-w-0 whitespace-pre-wrap text-text-soft [overflow-wrap:anywhere]">
        {head}
        <mark
          className={cn(
            "rounded-[3px] text-text-primary",
            removed
              ? "bg-[#ff9b94]/20 line-through decoration-[#ff9b94]/60"
              : "bg-[#7ee2a0]/20",
          )}
        >
          {changed}
        </mark>
        {tail}
      </code>
    </div>
  );
}

/** The exact edit that fixes the docs, as a small diff with the changed words marked. */
function SuggestedEdit({ edits }: { edits: DriftLineEdit[] }) {
  const lines = edits.map((e) => e.line);
  const where =
    lines.length === 1 ? `line ${lines[0]}` : `lines ${lines.join(", ")}`;
  const fixed = edits.map((e) => e.after).join("\n");
  return (
    <figure className="m-0 overflow-hidden rounded-md border border-border-subtle bg-base">
      <figcaption className="flex items-center justify-between gap-2 border-b border-border-subtle py-0.5 pl-3 pr-0.5">
        <span className="text-[11px] uppercase tracking-[0.06em] text-text-secondary">
          Suggested edit · {where}
        </span>
        <CopyButton
          text={fixed}
          label={
            edits.length === 1 ? "Copy the fixed line" : "Copy the fixed lines"
          }
        />
      </figcaption>
      <div className="py-1 font-mono text-[12.5px] leading-[1.65]">
        {edits.map((edit) => (
          <div key={edit.line}>
            <EditLine sign="-" text={edit.before} other={edit.after} />
            <EditLine sign="+" text={edit.after} other={edit.before} />
          </div>
        ))}
      </div>
    </figure>
  );
}

interface Props {
  repoId: string;
  finding: DriftFindingModel;
  active: boolean;
  onActivate: () => void;
  onToggleSuppressed?: (finding: DriftFindingModel) => void;
  pending?: boolean;
  /** Link to a commit on the repository's forge, when there is one. */
  commitHref?: (sha: string) => string | null;
  id: string;
}

export function DriftFinding({
  repoId,
  finding,
  active,
  onActivate,
  onToggleSuppressed,
  pending = false,
  commitHref,
  id,
}: Props) {
  const status = STATUS[finding.status];
  const label = finding.evidence?.target_claim
    ? "Contradicted by another page"
    : status.label;
  const isProblem =
    finding.status === "contradicted" || finding.status === "stale";
  const hasCode = Boolean(finding.code_file && finding.code_start);
  const evidence = finding.evidence ?? null;
  const hasRemoval = Boolean(
    finding.kind === "reference" &&
    evidence &&
    (evidence.commit || (evidence.before?.length ?? 0) > 0),
  );
  const confidence =
    isProblem && finding.confidence ? CONFIDENCE[finding.confidence] : null;
  const fix = isProblem && finding.suggestion ? finding.suggestion : null;

  return (
    <section
      id={id}
      aria-label={`${label}: ${finding.doc_file} line ${finding.doc_line}`}
      onMouseEnter={onActivate}
      onFocusCapture={onActivate}
      className={cn(
        "grid scroll-mt-24 grid-cols-1 items-start gap-x-8 gap-y-3 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]",
        finding.suppressed && "opacity-70",
      )}
    >
      <div className="flex min-w-0 flex-col gap-2.5">
        <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <span className={cn("font-medium", status.className)}>
            {label}
          </span>
          {confidence && (
            <span
              title={confidence.help}
              className={cn(
                "cursor-help rounded-full border px-2 py-px text-[11px] font-medium",
                confidence.className,
              )}
            >
              {confidence.label}
              <span className="sr-only">: {confidence.help}</span>
            </span>
          )}
          {finding.kind && (
            <span className="text-text-secondary">· {KIND[finding.kind]}</span>
          )}
        </p>
        <figure className="m-0 flex flex-col gap-1.5">
          <figcaption className="font-mono text-xs text-text-secondary">
            {finding.doc_file}:{finding.doc_line}
          </figcaption>
          <blockquote
            className={cn(
              "border-l-2 pl-3 text-[15px] leading-[1.65] text-text-primary [overflow-wrap:anywhere]",
              active ? "border-lure" : "border-border-strong",
            )}
          >
            <InlineMarkdown text={statementText(finding.claim)} />
          </blockquote>
        </figure>
        {finding.reason && (
          <p className="text-sm leading-relaxed text-text-soft">
            <InlineMarkdown
              text={hasRemoval ? headline(finding.reason) : finding.reason}
            />
          </p>
        )}
        {!isProblem && finding.suggestion && (
          <p className="text-sm text-text-soft">
            The code has{" "}
            <code className="rounded bg-muted px-1 font-mono text-[13px] text-text-primary">
              {finding.suggestion}
            </code>
            .
          </p>
        )}
        {isProblem && finding.fix && finding.fix.length > 0 && (
          <SuggestedEdit edits={finding.fix} />
        )}
        <div className="flex flex-wrap items-center gap-x-1 gap-y-1">
          {fix && (
            <span className="mr-2 inline-flex items-center gap-1.5 rounded-md border border-border-subtle bg-base py-0.5 pl-2.5 pr-0.5 text-[13px] text-text-soft">
              {finding.kind === "value" ? "The code has" : "Use"}
              <code className="font-mono text-[13px] text-text-primary [overflow-wrap:anywhere]">
                {fix}
              </code>
              <CopyButton text={fix} label={`Copy ${fix}`} />
            </span>
          )}
          {finding.repo_dismissal != null ? (
            <span
              className="inline-flex min-h-[30px] items-start gap-1.5 px-2 py-1.5 text-xs text-text-muted [overflow-wrap:anywhere]"
              title="To show it again, remove its ID from [drift.dismissed] in .glowfin.toml"
            >
              <EyeOff size={13} aria-hidden="true" className="mt-px shrink-0" />
              <span>
                Dismissed in <code className="font-mono">.glowfin.toml</code>
                {finding.repo_dismissal ? `: ${finding.repo_dismissal}` : ""}
              </span>
            </span>
          ) : (
            onToggleSuppressed &&
            finding.fingerprint &&
            (isProblem || finding.suppressed) && (
              <button
                type="button"
                onClick={() => onToggleSuppressed(finding)}
                disabled={pending}
                title={
                  finding.suppressed
                    ? "Show this finding again"
                    : "Not a problem: hide it from this and later reports"
                }
                className="inline-flex min-h-[30px] items-center gap-1.5 rounded-md px-2 text-xs text-text-secondary transition-colors hover:bg-muted hover:text-text-primary disabled:opacity-60"
              >
                {pending ? (
                  <Loader2 size={13} className="animate-spin" />
                ) : finding.suppressed ? (
                  <Eye size={13} aria-hidden="true" />
                ) : (
                  <EyeOff size={13} aria-hidden="true" />
                )}
                {finding.suppressed ? "Restore" : "Dismiss"}
              </button>
            )
          )}
        </div>
      </div>

      {hasCode ? (
        <CodeFigure
          repoId={repoId}
          file={finding.code_file as string}
          start={finding.code_start as number}
          end={finding.code_end ?? (finding.code_start as number)}
          symbol={finding.code_symbol}
          tone={active ? "active" : "idle"}
        />
      ) : hasRemoval && evidence ? (
        <RemovalFigure
          finding={finding}
          evidence={evidence}
          commitHref={
            evidence.commit && evidence.published && commitHref
              ? commitHref(evidence.commit)
              : null
          }
          active={active}
        />
      ) : (
        <p className="rounded-[10px] border border-dashed border-border-default px-4 py-3 text-sm leading-relaxed text-text-secondary">
          {finding.status === "stale"
            ? "The name isn't in the code any more."
            : "No code settles this statement."}
        </p>
      )}
    </section>
  );
}
