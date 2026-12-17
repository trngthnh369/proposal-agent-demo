import { useEffect, useState } from "react";

import { api } from "./api/client";
import type { Meta } from "./api/types";
import { BriefPage } from "./components/BriefPage";
import { RunPage } from "./components/RunPage";
import { navigate, useRoute } from "./lib/router";

type MetaState = { kind: "loading" } | { kind: "ready"; meta: Meta } | { kind: "error" };

export function App() {
  const route = useRoute();
  const [meta, setMeta] = useState<MetaState>({ kind: "loading" });

  useEffect(() => {
    const controller = new AbortController();
    api
      .meta(controller.signal)
      .then((value) => setMeta({ kind: "ready", meta: value }))
      .catch(() => {
        if (!controller.signal.aborted) {
          setMeta({ kind: "error" });
        }
      });
    return () => controller.abort();
  }, []);

  return (
    <>
      <header className="app-header">
        <a
          className="app-title"
          href="/"
          onClick={(event) => {
            event.preventDefault();
            navigate("/");
          }}
        >
          Proposal agent
        </a>
        <ModeBadge state={meta} />
      </header>
      <main className="app-main">
        {meta.kind === "error" && (
          <p role="alert" className="notice notice-error">
            The API is unreachable. Is the compose stack running?
          </p>
        )}
        {meta.kind === "ready" &&
          (route.page === "run" ? (
            <RunPage key={route.runId} runId={route.runId} meta={meta.meta} />
          ) : (
            <BriefPage meta={meta.meta} />
          ))}
        {meta.kind === "loading" && <p role="status">Connecting to the API...</p>}
      </main>
    </>
  );
}

function ModeBadge({ state }: { state: MetaState }) {
  if (state.kind !== "ready") {
    return null;
  }
  const mock = state.meta.mode === "mock";
  return (
    <span
      data-testid="mode-badge"
      className={`badge ${mock ? "badge-mock" : "badge-live"}`}
      title={mock ? "Deterministic mock model, no keys, no cost" : "Real model providers"}
    >
      {mock ? "Mock mode" : "Live mode"}
    </span>
  );
}
