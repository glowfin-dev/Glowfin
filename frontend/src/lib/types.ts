// Shared TypeScript types mirroring the FastAPI backend contracts (see src/glowfin/api).

export type RepoStatus = "pending" | "indexing" | "ready" | "error";

export interface Repo {
  id: string;
  name: string;
  source: string;
  status: RepoStatus;
  head_sha: string | null;
  num_files: number;
  num_chunks: number;
  languages: string[];
  error: string | null;
  created_at: string;
  updated_at: string;
  /** Browsable URL of the `origin` remote, when it is a web host. */
  web_url?: string | null;
  forge?:
    | "github"
    | "gitlab"
    | "bitbucket"
    | "gitea"
    | "azure"
    | "other"
    | null;
  /** Latest indexing event while the repo is being indexed (also while a ready repo is still
   * being embedded). */
  progress?: IndexProgressEvent | null;
  /** Sections not yet searchable by meaning (embedding unfinished); 0 when complete. */
  vectors_pending?: number;
  /** Sections meant to be searchable by meaning (tests only when embedded); 0 if not recorded. */
  vectors_total?: number;
}

export interface AddRepoRequest {
  name?: string;
  path?: string;
  url?: string;
  ref?: string;
}

// --- Ask SSE events ----------------------------------------------------------

export interface Citation {
  file: string;
  start: number;
  end: number;
  symbol: string | null;
}

export type GroundingVerdict = "high" | "medium" | "low" | "none";

export interface SentenceCheck {
  text: string;
  score: number;
  label: "verified" | "weak" | "unsupported";
}

export interface Grounding {
  score: number;
  verdict: GroundingVerdict;
  below_threshold?: boolean;
  sentences?: SentenceCheck[];
}

// Tokens an answer cost (from the `usage` event).
export interface Usage {
  prompt_tokens: number;
  cached_tokens: number;
  completion_tokens: number;
  calls: number;
  cached_answer?: boolean;
}

export type AskErrorType =
  | "not_found"
  | "token_limit"
  | "validation_failed"
  | "llm_error"
  | "rate_limited"
  | "llm_unconfigured"
  | "llm_model_unavailable"
  | "budget_exhausted"
  | "reindex_required"
  | "network"
  | "request_failed";

export interface AskError {
  message: string;
  type: AskErrorType;
}

export type AskEvent =
  | { event: "token"; data: { text: string } }
  | { event: "citation"; data: Citation }
  | { event: "grounding"; data: Grounding }
  | { event: "done"; data: { total_citations: number } }
  | { event: "error"; data: { message: string; type: AskErrorType } };

// --- Index SSE events --------------------------------------------------------

export interface IndexProgressEvent {
  // "scan" | "parse" | "store" | "ready" (searchable by words and names) | "embed" | "done"
  // | "error"
  stage: string;
  message: string;
  current?: number;
  total?: number;
  eta_seconds?: number | null; // while embedding: estimated seconds left
}

// --- Drift -------------------------------------------------------------------

export type DriftStatus = "supported" | "contradicted" | "stale" | "not_found";

/** Which check decided: names and values need no LLM; claims were judged by the LLM. */
export type DriftKind = "reference" | "value" | "claim";

export interface DriftFinding {
  claim: string;
  doc_file: string;
  doc_line: number;
  status: DriftStatus;
  score: number;
  code_file: string | null;
  code_start: number | null;
  code_end: number | null;
  code_symbol: string | null;
  code_excerpt: string;
  /** One-line explanation of the verdict (empty for older reports). */
  reason?: string;
  kind?: DriftKind;
  /** The name or value the code has instead ("did you mean"). */
  suggestion?: string | null;
  /** The name or key a reference or value check is about. */
  subject?: string | null;
  /** Identity across runs (independent of the line), used to suppress a finding. */
  fingerprint?: string;
  suppressed?: boolean;
  /** Why, when the repository dismissed it in `.glowfin.toml` (undone there, not in the app). */
  repo_dismissal?: string | null;
  /** How sure the check is: "high" has hard evidence (CI fails on it by default). */
  confidence?: DriftConfidence;
  /** What backs a name check (the removing commit, where the name was) or a value check. */
  evidence?: DriftEvidence | null;
  /** The documentation's role ("current", "process", ...). */
  doc_role?: string;
  /** A certain fix (a renamed name, a moved file, a changed default) as line edits. */
  fix?: DriftLineEdit[] | null;
}

/** One line of a documentation file, before and after a fix. */
export interface DriftLineEdit {
  line: number;
  before: string;
  after: string;
}

export type DriftConfidence = "high" | "medium" | "low";

export interface DriftEvidence {
  /** The commit that removed the name, its date (ISO) and subject. */
  commit?: string | null;
  date?: string | null;
  subject?: string | null;
  /** Lines that had the name just before it was removed: [path, line, text]. */
  before?: [string, number, string][];
  /** The project defined the name (rather than only using someone else's). */
  defined?: boolean;
  read_from_env?: boolean;
  /** The commit is on the remote's branch, so a link to it on the forge works. */
  published?: boolean;
  /** Value checks: what kind of binding sets the default, and how many places do. */
  binding?: string;
  sites?: number;
  /** What the docs wrote: "path", "env", ... and for broken links "link" or "anchor". */
  mention?: string;
  /** Broken links: the repository path the link leads to, where the file went, and the
   * heading that gave the anchor (with the one that replaced it). */
  target?: string | null;
  moved_to?: string | null;
  heading?: string | null;
  new_heading?: string | null;
  /** Two pages that disagree: what the page in `target` says, and where. */
  target_line?: number;
  target_claim?: string;
  target_value?: string;
}

export interface DriftReport {
  repo: string;
  counts: Record<DriftStatus, number> & {
    suppressed?: number;
    /** Problems below the report's confidence, left out of the counts above. */
    hidden?: number;
  } & Partial<Record<DriftConfidence, number>>;
  has_contradictions: boolean;
  findings: DriftFinding[];
  /** Something that went differently, e.g. no LLM was available for part of the run. */
  notice?: string;
  /** The least certain findings the report lists. */
  min_confidence?: DriftConfidence;
  /** Documentation not checked, by role: {"translation": 12, "history": 3}. */
  skipped_docs?: Record<string, number>;
  /** Limits of the run (a shallow clone, no git history). */
  notes?: string[];
  /** Documentation statements read (every one goes through the checks that need no LLM). */
  statements?: number | null;
}

/** Progress while a drift check runs (`progress` events of the drift stream). */
export interface DriftProgressEvent {
  stage: "references" | "values" | "links" | "claims" | "done" | string;
  message: string;
  current: number;
  total: number;
}

// --- Conversations -------------------------------------------------------------

export interface Conversation {
  id: string;
  repo_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface MessageMeta {
  /** The commit the answer was written from. */
  commit?: string | null;
  /** Sentences left out because their citations didn't hold up. */
  dropped?: number;
  citations?: Citation[];
  grounding?: Grounding;
  usage?: Usage;
  error?: AskError;
  notice?: { message: string };
  read?: { excerpts: number; files: number | null };
  feedback?: { rating: "up" | "down"; note?: string | null; at: string };
  deep?: boolean;
  incomplete?: boolean;
  seconds?: number;
}

export interface StoredMessage {
  id: number;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  meta: MessageMeta;
  created_at: string;
}

export interface ConversationDetail extends Conversation {
  messages: StoredMessage[];
}

export interface FailedRetry {
  error: AskError;
  deep: boolean;
}

/** One answer as the chat shows it, whether it is streaming in or was loaded from history. */
export interface AnswerView {
  content: string;
  citations: Citation[];
  grounding: Grounding | null;
  usage: Usage | null;
  error: AskError | null;
  failedRetry?: FailedRetry;
  notice: string | null;
  /** Progress messages seen so far ("Searching the code", "Reading 6 excerpts ..."). */
  steps: string[];
  read: { excerpts: number; files: number | null } | null;
  streaming: boolean;
  incomplete: boolean;
  deep: boolean;
  seconds: number | null;
  messageId: number | null;
  feedback: "up" | "down" | null;
  commit: string | null;
  dropped: number;
}

// --- Code ----------------------------------------------------------------------

export interface CodeLinks {
  editor: string | null;
  permalink: string | null;
}

export interface FileExcerpt {
  path: string;
  language: string;
  start: number;
  end: number;
  first: number;
  total_lines: number;
  lines: string[];
  links: CodeLinks;
}

export interface FileHit {
  path: string;
  language: string;
}

/** A definition to focus a question on (from the symbol search). */
export interface SymbolHit {
  name: string;
  kind: string;
  file: string;
  start: number;
  end: number;
  signature: string;
}

export interface Suggestion {
  title: string;
  detail: string;
  prompt: string;
}

export interface Focus {
  file: string;
  line: number;
}

/** A definition (or line) an answer is focused on, with what to call it. */
export interface FocusChoice extends Focus {
  label: string;
}

// --- Settings, usage, models ---------------------------------------------------

export type LLMBackend =
  "groq" | "anthropic" | "openai" | "openai-compatible" | "ollama";
export type EditorName =
  | "vscode"
  | "cursor"
  | "windsurf"
  | "zed"
  | "idea"
  | "pycharm"
  | "sublime"
  | "none";

export interface KeyStatus {
  variable: string;
  set: boolean;
  source: "environment" | "saved" | "config" | null;
}

export interface Settings {
  generation: {
    llm_backend: LLMBackend;
    llm_model: string;
    base_url: string | null;
    fallback_model: string | null;
    daily_token_budget: number;
  };
  ui: { editor: EditorName };
  keys: Record<Exclude<LLMBackend, "ollama">, KeyStatus>;
  /** "section.key" -> what sets it instead (an environment variable or the project file). */
  locked: Record<string, string>;
  files: { config: string; credentials: string };
  llm_ready: boolean;
  /** Why the model's address is refused: the project's files set it, not the user. */
  llm_refused: string | null;
}

export interface SettingsChanges {
  generation?: Partial<{
    llm_backend: LLMBackend;
    llm_model: string;
    base_url: string;
    daily_token_budget: number;
  }>;
  editor?: EditorName;
  api_key?: string;
  api_key_backend?: LLMBackend;
}

export interface UsageRow {
  backend: string;
  model: string;
  prompt_tokens: number;
  cached_tokens: number;
  completion_tokens: number;
  calls: number;
}

export interface UsageToday {
  billed_tokens: number;
  budget: number;
  models: UsageRow[];
}

export interface ModelStatus {
  name: string;
  role: string;
  ready: boolean;
  bytes: number;
}

export interface CheckResult extends DriftFinding {
  links?: CodeLinks;
}

// --- Diagrams and code tours ---------------------------------------------------------------

export type DiagramRole = "focus" | "caller" | "callee" | "module";

export interface DiagramNode {
  id: string;
  name: string;
  kind: string;
  file: string;
  start: number;
  end: number;
  role: DiagramRole;
}

export interface DiagramEdge {
  source: string;
  target: string;
  /** Call sites (call flow) or calls plus imports (module map) behind the arrow. */
  count: number;
}

export interface Diagram {
  kind: "calls" | "modules";
  title: string;
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  notes: string[];
  truncated: boolean;
  /** The same diagram as Mermaid text, for docs and pull requests. */
  mermaid: string;
}

export interface TourCheck {
  text: string;
  label: "verified" | "weak";
}

export interface TourStep {
  file: string;
  start: number;
  end: number;
  symbol: string;
  kind: string;
  language: string;
  signature: string;
  /** The first line of the docstring, shown when no note could be verified. */
  summary: string;
  /** Verified sentences, each ending with its [path:start-end] citation. */
  note: string;
  checks: TourCheck[];
  lines: string[];
}

export interface Tour {
  topic: string;
  repo: string;
  commit: string | null;
  steps: TourStep[];
  overview: string;
  /** Note sentences left out because the code didn't support them. */
  dropped: number;
  /** Whether an LLM wrote notes (false: the reading path only). */
  written: boolean;
  codetour: unknown;
  markdown: string;
}
