import { lazy, Suspense } from "react";
import type { ReactNode } from "react";
import { Loader2 } from "lucide-react";
import { Navigate, Route, Routes, useParams } from "react-router-dom";

import { AppShell } from "./components/shell/AppShell";
import { TokenPrompt } from "./components/shell/TokenPrompt";
import { useRepos } from "./hooks/useRepos";
import { useLastError } from "./hooks/useLastError";
import { connectionErrorMessage } from "./lib/api";
import { readPref } from "./lib/storage";
import { BriefsPage } from "./pages/BriefsPage";
import { WelcomePage } from "./pages/WelcomePage";
import { ChatStreamsProvider } from "./state/ChatStreamsProvider";

// Briefs are the first screen; the other sections load when first opened.
const ToursPage = lazy(() =>
  import("./pages/ToursPage").then((m) => ({ default: m.ToursPage })),
);
const MapPage = lazy(() =>
  import("./pages/MapPage").then((m) => ({ default: m.MapPage })),
);
const DriftReport = lazy(() =>
  import("./pages/DriftReport").then((m) => ({ default: m.DriftReport })),
);
const ReposPage = lazy(() =>
  import("./pages/ReposPage").then((m) => ({ default: m.ReposPage })),
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);

function Loading() {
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

const page = (element: ReactNode) => (
  <Suspense fallback={<Loading />}>{element}</Suspense>
);

/** "/": setup on first run, else the last repository opened (or the first one). */
function Home() {
  const repos = useRepos();
  const error = useLastError(repos, "repos");
  if (error) {
    // Not a first run: the list couldn't be read (the server may want its token, see
    // TokenPrompt, or be down).
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
        <p role="alert" className="text-sm text-text-secondary">
          Couldn&apos;t load your repositories: {connectionErrorMessage(error)}
        </p>
        <button
          type="button"
          onClick={() => void repos.refetch()}
          className="btn-secondary"
        >
          Try again
        </button>
      </div>
    );
  }
  if (repos.isLoading) return <Loading />;
  const list = repos.data ?? [];
  if (list.length === 0) return <Navigate to="/welcome" replace />;
  const last = readPref<string | null>("lastRepo", null);
  const target =
    list.find((r) => r.id === last) ??
    list.find((r) => r.status === "ready") ??
    list[0];
  return <Navigate to={`/r/${target.id}`} replace />;
}

/** Addresses from earlier versions of the app. */
function Legacy({ to }: { to: "chat" | "drift" }) {
  const { repoId } = useParams<{ repoId: string }>();
  return (
    <Navigate
      to={to === "chat" ? `/r/${repoId}` : `/r/${repoId}/drift`}
      replace
    />
  );
}

export default function App() {
  return (
    <ChatStreamsProvider>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/" element={<Home />} />
          <Route path="/welcome" element={<WelcomePage />} />
          <Route path="/repos" element={page(<ReposPage />)} />
          <Route path="/settings" element={page(<SettingsPage />)} />
          <Route path="/r/:repoId" element={<BriefsPage />} />
          <Route path="/r/:repoId/c/:conversationId" element={<BriefsPage />} />
          <Route path="/r/:repoId/tours" element={page(<ToursPage />)} />
          <Route path="/r/:repoId/map" element={page(<MapPage />)} />
          <Route path="/r/:repoId/drift" element={page(<DriftReport />)} />
          <Route path="/repos/:repoId/chat" element={<Legacy to="chat" />} />
          <Route path="/repos/:repoId/drift" element={<Legacy to="drift" />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
      <TokenPrompt />
    </ChatStreamsProvider>
  );
}
