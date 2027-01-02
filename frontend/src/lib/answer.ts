// Answers in the chat: citation numbering, sentences and the citations behind each, the view of
// a saved answer, and Markdown copies with permalinks.

import type {
  AnswerView,
  AskError,
  Citation,
  Grounding,
  Repo,
  SentenceCheck,
  StoredMessage,
} from "./types";

// Only paths with a reserved character use the extra colon. Leave items[1::2] alone.
const MARKER_ESCAPE = /%(?:5B|5D|20|3A)/;
const PATH_CHAR = /[^[\]\s:]/.source;
export const CITATION_PATH = `(?:(?=${PATH_CHAR}*${MARKER_ESCAPE.source})${PATH_CHAR}+:|${PATH_CHAR}+)`;

/** `[path/to/file.py:12-18]` or `[file.py:7]`, as the server writes citations. */
export const CITATION_RE = new RegExp(
  String.raw`\[(${CITATION_PATH}):(\d+)(?:-(\d+))?\]`,
  "g",
);

/** Only marked paths use escapes. Old answers can contain literal %20. */
export function decodeCitationPath(token: string): string {
  if (!token.endsWith(":") || !MARKER_ESCAPE.test(token)) return token;
  return token
    .slice(0, -1)
    .replace(/%(25|5B|5D|20|3A)/g, (_, hex: string) =>
      String.fromCharCode(parseInt(hex, 16)),
    );
}

export interface NumberedCitation {
  n: number;
  file: string;
  start: number;
  end: number;
  key: string;
  symbol: string | null;
}

export function citationKey(file: string, start: number, end: number): string {
  return `${file}:${start}-${end}`;
}

export function citationLabel(c: {
  file: string;
  start: number;
  end: number;
}): string {
  return c.end !== c.start
    ? `${c.file}:${c.start}-${c.end}`
    : `${c.file}:${c.start}`;
}

/** Unique citations in the order they first appear, numbered from 1. */
export function numberCitations(
  content: string,
  known: Citation[] = [],
): NumberedCitation[] {
  const symbols = new Map(
    known.map((c) => [citationKey(c.file, c.start, c.end), c.symbol]),
  );
  const out: NumberedCitation[] = [];
  const seen = new Set<string>();
  for (const match of content.matchAll(CITATION_RE)) {
    const file = decodeCitationPath(match[1]);
    const start = Number(match[2]);
    const end = match[3] ? Number(match[3]) : start;
    const key = citationKey(file, start, end);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      n: out.length + 1,
      file,
      start,
      end,
      key,
      symbol: symbols.get(key) ?? null,
    });
  }
  return out;
}

export interface Sentence {
  /** The sentence as written, citations included. */
  text: string;
  /** The sentence without its citations. */
  plain: string;
  keys: string[];
}

/** Split an answer into sentences (each verified sentence ends with . ! or ?). */
export function splitSentences(content: string): Sentence[] {
  const parts = content
    .split(/(?<=[.!?])\s+(?=[A-Z0-9`"'(*_-])|\n{2,}/)
    .map((s) => s.trim())
    .filter(Boolean);
  return parts.map((text) => {
    const keys: string[] = [];
    for (const m of text.matchAll(CITATION_RE)) {
      keys.push(
        citationKey(
          decodeCitationPath(m[1]),
          Number(m[2]),
          m[3] ? Number(m[3]) : Number(m[2]),
        ),
      );
    }
    const plain = text
      .replace(CITATION_RE, "")
      .replace(/\s+([.,;:!?])/g, "$1")
      .trim();
    return { text, plain, keys };
  });
}

export function emptyAnswer(): AnswerView {
  return {
    content: "",
    citations: [],
    grounding: null,
    usage: null,
    error: null,
    notice: null,
    steps: [],
    read: null,
    streaming: true,
    incomplete: false,
    deep: false,
    seconds: null,
    messageId: null,
    feedback: null,
    commit: null,
    dropped: 0,
  };
}

/** A saved answer as the chat shows it. */
export function fromStored(message: StoredMessage): AnswerView {
  const meta = message.meta ?? {};
  return {
    content: message.content,
    citations: meta.citations ?? [],
    grounding: meta.grounding ?? null,
    usage: meta.usage ?? null,
    error: meta.error ?? null,
    notice: meta.notice?.message ?? null,
    steps: [],
    read: meta.read ?? null,
    streaming: false,
    incomplete: Boolean(meta.incomplete),
    deep: Boolean(meta.deep),
    seconds: meta.seconds ?? null,
    messageId: message.id,
    feedback: meta.feedback?.rating ?? null,
    commit: meta.commit ?? null,
    dropped: meta.dropped ?? 0,
  };
}

export function fromStoredWithFailure(
  message: StoredMessage,
  failure: { messageId: number; error: AskError; deep: boolean } | undefined,
): AnswerView {
  const answer = fromStored(message);
  if (
    message.role !== "assistant" ||
    !failure ||
    failure.messageId !== message.id
  )
    return answer;
  return {
    ...answer,
    failedRetry: { error: failure.error, deep: failure.deep },
  };
}

const normal = (text: string) => text.toLowerCase().replace(/[^a-z0-9]+/g, "");

/** One sentence of an answer, as a brief shows it: the claim and the code it cites. */
export interface Claim {
  n: number;
  /** The sentence without its citations (Markdown inline: `code`, **bold**). */
  text: string;
  cites: NumberedCitation[];
  /** How well the cited lines support it, once the answer has been checked. */
  check: SentenceCheck | null;
}

/** The element id of claim `n` of a brief's section. */
export function claimId(section: number, n: number): string {
  return `claim-${section}-${n}`;
}

/** How an answer says which part of the question the code it read doesn't show. */
const GAP_RE = /^\W*not shown\s*:\s*/i;

/** The "Not shown: ..." notes of an answer, without their lead-in. They claim nothing. */
export function gapsOf(content: string): string[] {
  return splitSentences(content)
    .filter((s) => GAP_RE.test(s.plain))
    .map((s) => s.plain.replace(GAP_RE, ""));
}

/** The sentences of an answer as claims, numbered from 1, with their citations and checks.
 * "Not shown" notes are left out (see `gapsOf`). */
export function claimsOf(
  content: string,
  citations: Citation[],
  grounding: Grounding | null,
): Claim[] {
  const numbered = numberCitations(content, citations);
  const byKey = new Map(numbered.map((c) => [c.key, c]));
  const checks = grounding?.sentences ?? [];
  const sentences = splitSentences(content).filter(
    (s) => !GAP_RE.test(s.plain),
  );
  return sentences.map((sentence, i) => {
    const cites = [...new Set(sentence.keys)]
      .map((k) => byKey.get(k))
      .filter((c): c is NumberedCitation => Boolean(c));
    const plain = normal(sentence.plain);
    const check =
      checks.find((c) => normal(c.text) === plain) ??
      checks.find((c) => {
        const t = normal(c.text);
        return t.length > 12 && (plain.includes(t) || t.includes(plain));
      }) ??
      null;
    return { n: i + 1, text: sentence.plain, cites, check };
  });
}

/** A link to lines of a file at the indexed commit, mirroring the server's permalinks. */
export function permalink(
  repo: Pick<Repo, "web_url" | "forge" | "head_sha"> | undefined,
  path: string,
  start: number,
  end: number,
): string | null {
  if (!repo?.web_url || !repo.head_sha) return null;
  const file = path.split("/").map(encodeURIComponent).join("/");
  if (repo.forge === "gitlab") {
    return `${repo.web_url}/-/blob/${repo.head_sha}/${file}#L${start}${
      end !== start ? `-${end}` : ""
    }`;
  }
  if (repo.forge === "bitbucket") {
    return `${repo.web_url}/src/${repo.head_sha}/${file}#lines-${start}${
      end !== start ? `:${end}` : ""
    }`;
  }
  if (repo.forge === "azure") {
    // The selection stops before column 1 of `lineEnd`.
    return `${repo.web_url}?path=/${file}&version=GC${
      repo.head_sha
    }&line=${start}&lineEnd=${end + 1}&lineStartColumn=1&lineEndColumn=1`;
  }
  const blob = repo.forge === "gitea" ? "src/commit" : "blob";
  return `${repo.web_url}/${blob}/${repo.head_sha}/${file}#L${start}${
    end !== start ? `-L${end}` : ""
  }`;
}

/** The answer as Markdown: citations become links to the forge when there is one. */
export function answerMarkdown(
  content: string,
  repo: Repo | undefined,
): string {
  return content.replace(
    CITATION_RE,
    (_m, token: string, s: string, e?: string) => {
      const file = decodeCitationPath(token);
      const start = Number(s);
      const end = e ? Number(e) : start;
      const label = citationLabel({ file, start, end });
      const url = permalink(repo, file, start, end);
      return url ? `[${label}](${url})` : `\`${label}\``;
    },
  );
}

/** "Searched the code, read 6 excerpts from 4 files, verified 3 of 3 sentences". */
export function activitySummary(answer: AnswerView): string {
  const parts = ["Searched the code"];
  if (answer.read) {
    const files = answer.read.files;
    parts.push(
      `read ${answer.read.excerpts} excerpt${
        answer.read.excerpts === 1 ? "" : "s"
      }` + (files ? ` from ${files} file${files === 1 ? "" : "s"}` : ""),
    );
  }
  const sentences = answer.grounding?.sentences ?? [];
  if (sentences.length > 0) {
    const verified = sentences.filter((s) => s.label === "verified").length;
    parts.push(
      `verified ${verified} of ${sentences.length} sentence${
        sentences.length === 1 ? "" : "s"
      }`,
    );
  }
  return parts.join(", ");
}

export function formatTokens(n: number): string {
  if (n >= 10_000) return `${Math.round(n / 1000)}k`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}
