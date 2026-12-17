import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError } from "../api/client";
import { followRunEvents, type RunEvent } from "../api/sse";
import { isTerminal, type Ledger, type Meta, type RunView } from "../api/types";
import { CostPanel } from "./CostPanel";
import { OutcomePanel } from "./OutcomePanel";
import { RetrievalPanel } from "./RetrievalPanel";
import { ReviewPanel } from "./ReviewPanel";
import { Timeline } from "./Timeline";

const REFRESH_RETRY_MS = 3000;

const STATUS_LABELS: Record<string, string> = {
  queued: "Queued",
  running: "Drafting",
  awaiting_review: "Awaiting review",
  resuming: "Applying decision",
  delivering: "Creating tasks",
  completed: "Completed",
  rejected: "Rejected",
  failed: "Failed",
  delivery_failed: "Delivery failed",
};

interface RunPageProps {
  runId: string;
  meta: Meta;
  /** Delay before retrying a failed load (test seam). */
  refreshRetryMs?: number;
}

export function RunPage({ runId, meta, refreshRetryMs = REFRESH_RETRY_MS }: RunPageProps) {
  const [run, setRun] = useState<RunView | null>(null);
  const [ledger, setLedger] = useState<Ledger | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [connection, setConnection] = useState<"open" | "reconnecting" | "closed">("closed");
  const [notFound, setNotFound] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const runRef = useRef<RunView | null>(null);
  const requestRef = useRef(0);

  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const refresh = useCallback((): Promise<void> => {
    const load = (): Promise<void> => {
      const request = (requestRef.current += 1);
      if (retryTimer.current !== null) {
        clearTimeout(retryTimer.current);
        retryTimer.current = null;
      }
      // Run and ledger settle independently: a ledger error never leaves the status stale.
      return Promise.allSettled([api.run(runId), api.ledger(runId)]).then(([view, costs]) => {
        // A slower, older answer must not overwrite a newer one.
        if (request !== requestRef.current) {
          return;
        }
        if (costs.status === "fulfilled") {
          setLedger(costs.value);
        }
        if (view.status === "fulfilled") {
          runRef.current = view.value;
          setRun(view.value);
          setLoadError(false);
          return;
        }
        if (view.reason instanceof ApiError && view.reason.status === 404) {
          setNotFound(true);
          return;
        }
        // No event may follow (the stream closes after a terminal event): retry on a timer.
        setLoadError(true);
        retryTimer.current = setTimeout(() => void load(), refreshRetryMs);
      });
    };
    return load();
  }, [runId, refreshRetryMs]);

  useEffect(
    () => () => {
      if (retryTimer.current !== null) {
        clearTimeout(retryTimer.current);
      }
    },
    [],
  );

  const reload = useCallback(
    (message?: string) => {
      setNotice(message ?? null);
      return refresh();
    },
    [refresh],
  );

  useEffect(() => {
    void refresh();
    const stream = followRunEvents(
      api.eventsPath(runId),
      {
        onEvent: (event) => {
          setEvents((current) => [...current, event]);
          // The run view is the source of truth: `running` has no event of its own, and the
          // retrieval mode and costs change as nodes finish. Older answers are dropped.
          void refresh();
        },
        onReconnect: () => void refresh(),
        onConnection: setConnection,
        onNotFound: () => setNotFound(true),
        isFinished: () => (runRef.current ? isTerminal(runRef.current.status) : false),
      },
    );
    return () => stream.close();
  }, [runId, refresh]);

  if (notFound) {
    return (
      <p role="alert" className="notice notice-error">
        This run does not exist.
      </p>
    );
  }

  const status = run?.status ?? "queued";
  const live = run !== null && !isTerminal(status) && status !== "awaiting_review";

  return (
    <div className="run-layout">
      <section aria-labelledby="run-heading" className="panel run-summary wide">
        <h1 id="run-heading">Run</h1>
        <p className="run-id">
          <span className="muted">Run id </span>
          <code>{runId}</code>
        </p>
        <p>
          <span className="muted">Status </span>
          <span data-testid="run-status" className={`status status-${status}`} role="status">
            {STATUS_LABELS[status] ?? status}
          </span>
          {live && connection === "reconnecting" && (
            <span className="muted"> (reconnecting to the event stream...)</span>
          )}
        </p>
        {run?.failure_reason && status === "failed" && (
          <p className="notice notice-error">The run failed: {run.failure_reason}</p>
        )}
        {notice && (
          <p role="alert" className="notice notice-warning" data-testid="run-notice">
            {notice}
          </p>
        )}
        {loadError && (
          <p role="alert" className="notice notice-error">
            The run could not be loaded. Retrying...
          </p>
        )}
      </section>

      <Timeline events={events} />

      {run && <RetrievalPanel run={run} />}

      {run && status === "awaiting_review" && run.proposal && (
        <ReviewPanel
          key={`${run.run_id}:${run.proposal.version}`}
          runId={run.run_id}
          proposal={run.proposal}
          gateResults={run.gate_results}
          onReload={reload}
        />
      )}

      {run && status !== "awaiting_review" && (
        <OutcomePanel run={run} onRetried={() => reload()} />
      )}

      {ledger && <CostPanel ledger={ledger} meta={meta} traceUrl={run?.trace_url ?? null} />}
    </div>
  );
}
