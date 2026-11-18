import { useEffect, useState } from "react";

import { fetchHealth, type Health } from "./health";

type State = { kind: "loading" } | { kind: "ready"; health: Health } | { kind: "error" };

export function App() {
  const [state, setState] = useState<State>({ kind: "loading" });

  useEffect(() => {
    const controller = new AbortController();
    fetchHealth(controller.signal)
      .then((health) => setState({ kind: "ready", health }))
      .catch((error: unknown) => {
        if (!controller.signal.aborted) {
          console.warn("health check failed", error);
          setState({ kind: "error" });
        }
      });
    return () => controller.abort();
  }, []);

  return (
    <main>
      <h1>Proposal agent</h1>
      <p>Paste a client brief, review the drafted proposal and quote, approve to create tasks.</p>
      <StatusLine state={state} />
    </main>
  );
}

function StatusLine({ state }: { state: State }) {
  if (state.kind === "loading") {
    return <p role="status">Checking the API...</p>;
  }
  if (state.kind === "error") {
    return <p role="alert">The API is unreachable.</p>;
  }
  const { mode, db } = state.health;
  return (
    <p role="status">
      <span data-testid="mode-badge">{mode === "mock" ? "Mock mode" : "Live mode"}</span>
      {db === "ok" ? " - database connected" : " - database unreachable"}
    </p>
  );
}
