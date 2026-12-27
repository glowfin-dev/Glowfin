// Typed fetch wrappers for the Glowfin API. Same-origin in production; the Vite dev server
// proxies /api to the FastAPI backend (see vite.config.ts).

import type {
  AddRepoRequest,
  CheckResult,
  Conversation,
  ConversationDetail,
  Diagram,
  DriftReport,
  FileExcerpt,
  FileHit,
  ModelStatus,
  Repo,
  Settings,
  SettingsChanges,
  StoredMessage,
  Suggestion,
  SymbolHit,
  UsageToday,
} from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export function connectionErrorMessage(error: Error): string {
  return error instanceof ApiError ? error.message : "Can't reach the server.";
}

/** Poll slowly after a dropped connection or server error. Repeating a missing or
 * unauthorised request won't help, and a 401 would keep reopening the token prompt. */
export function retryInterval(error: Error | null): number | false {
  if (!error) return false;
  if (error instanceof ApiError && error.status < 500) return false;
  return 5000;
}

/** The human-readable message of a FastAPI error body (`{"detail": ...}`), or the raw text. */
export function errorMessage(text: string, fallback: string): string {
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      const first = body.detail[0] as { msg?: string; loc?: unknown[] };
      const field = Array.isArray(first.loc)
        ? first.loc.slice(1).join(".")
        : "";
      return field ? `${field}: ${first.msg}` : (first.msg ?? fallback);
    }
  } catch {
    // not JSON
  }
  return text || fallback;
}

/** Fired when the server wants its API token; the app then asks for it (see TokenPrompt). */
export const TOKEN_REQUIRED_EVENT = "glowfin:token-required";

export function noteUnauthorised(response: Response): void {
  if (response.status === 401)
    window.dispatchEvent(new Event(TOKEN_REQUIRED_EVENT));
}

/** Send the server's API token; on success the server sets its cookie for this browser. */
export async function signIn(token: string): Promise<void> {
  const response = await fetch("/api/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!response.ok) {
    const text = await response.text().catch(() => "");
    throw new ApiError(
      response.status,
      errorMessage(text, response.statusText),
    );
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  noteUnauthorised(response);
  if (!response.ok) {
    const text = await response.text().catch(() => "");
    throw new ApiError(
      response.status,
      errorMessage(text, response.statusText),
    );
  }
  if (response.status === 204) return undefined as T;
  const type = response.headers.get("content-type") ?? "";
  if (!type.includes("json")) return (await response.text()) as T;
  return (await response.json()) as T;
}

const json = (method: string, body: unknown): RequestInit => ({
  method,
  body: JSON.stringify(body),
});

const repo = (id: string) => `/api/repos/${encodeURIComponent(id)}`;

export const api = {
  listRepos: () => request<Repo[]>("/api/repos"),
  getRepo: (id: string) => request<Repo>(repo(id)),
  addRepo: (body: AddRepoRequest) =>
    request<Repo>("/api/repos", json("POST", body)),
  deleteRepo: (id: string) => request<void>(repo(id), { method: "DELETE" }),
  reindexRepo: (id: string) =>
    request<Repo>(`${repo(id)}/reindex`, { method: "POST" }),

  listConversations: (id: string, q = "") =>
    request<Conversation[]>(
      `${repo(id)}/conversations${q ? `?q=${encodeURIComponent(q)}` : ""}`,
    ),
  getConversation: (id: string, cid: string) =>
    request<ConversationDetail>(`${repo(id)}/conversations/${cid}`),
  renameConversation: (id: string, cid: string, title: string) =>
    request<Conversation>(
      `${repo(id)}/conversations/${cid}`,
      json("PATCH", { title }),
    ),
  deleteConversation: (id: string, cid: string) =>
    request<void>(`${repo(id)}/conversations/${cid}`, { method: "DELETE" }),
  exportConversation: (id: string, cid: string) =>
    request<string>(`${repo(id)}/conversations/${cid}/export`),
  rateAnswer: (
    id: string,
    cid: string,
    mid: number,
    rating: "up" | "down" | null,
  ) =>
    request<StoredMessage>(
      `${repo(id)}/conversations/${cid}/messages/${mid}/feedback`,
      json("POST", { rating }),
    ),

  fileExcerpt: (
    id: string,
    path: string,
    start: number,
    end: number,
    context = 8,
  ) =>
    request<FileExcerpt>(
      `${repo(id)}/file?${new URLSearchParams({
        path,
        start: String(start),
        end: String(end),
        context: String(context),
      })}`,
    ),
  findFiles: (id: string, q: string) =>
    request<FileHit[]>(`${repo(id)}/files?q=${encodeURIComponent(q)}`),
  findSymbols: (id: string, q: string) =>
    request<SymbolHit[]>(`${repo(id)}/symbols?q=${encodeURIComponent(q)}`),
  suggestions: (id: string) => request<Suggestion[]>(`${repo(id)}/suggestions`),
  check: (id: string, text: string) =>
    request<CheckResult>(`${repo(id)}/check`, json("POST", { text })),
  callDiagram: (id: string, file: string, line: number, depth = 2) =>
    request<Diagram>(
      `${repo(id)}/diagram/calls?${new URLSearchParams({
        file,
        line: String(line),
        depth: String(depth),
      })}`,
    ),
  moduleDiagram: (id: string, path = "") =>
    request<Diagram>(
      `${repo(id)}/diagram/modules${path ? `?path=${encodeURIComponent(path)}` : ""}`,
    ),

  runDrift: (id: string) =>
    request<DriftReport>(`${repo(id)}/drift`, { method: "POST" }),
  latestDrift: (id: string) => request<DriftReport>(`${repo(id)}/drift/latest`),
  suppressDrift: (id: string, fingerprint: string, suppressed: boolean) =>
    request<DriftReport>(
      `${repo(id)}/drift/suppress`,
      json("POST", { fingerprint, suppressed }),
    ),

  getSettings: () => request<Settings>("/api/settings"),
  saveSettings: (changes: SettingsChanges) =>
    request<Settings>("/api/settings", json("PUT", changes)),
  usage: () => request<UsageToday>("/api/usage"),
  models: () =>
    request<{ models: ModelStatus[]; ready: boolean }>("/api/models"),
};

export const endpoints = {
  ask: (id: string) => `${repo(id)}/ask`,
  tour: (id: string) => `${repo(id)}/tour`,
  index: (id: string) => `${repo(id)}/index`,
  driftStream: (id: string) => `${repo(id)}/drift/stream`,
  pullModels: () => "/api/models/pull",
};
