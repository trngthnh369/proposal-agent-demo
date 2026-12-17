import { useState } from "react";

import { api, describeError } from "../api/client";
import type { RunView, TaskRef } from "../api/types";
import { formatAmount } from "../lib/money";

interface OutcomePanelProps {
  run: RunView;
  onRetried: () => void | Promise<void>;
}

const TARGET_LABELS: Record<string, string> = {
  epic: "Jira epic",
  issue: "Jira issue",
  deal: "CRM deal",
};

/** Delivery state, task references, retry-delivery and the mock payload link. */
export function OutcomePanel({ run, onRetried }: OutcomePanelProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const status = run.status;
  const decided = ["resuming", "delivering", "completed", "delivery_failed", "rejected"].includes(status);
  if (!decided) {
    return null;
  }

  const retry = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.retryDelivery(run.run_id);
    } catch (err) {
      setError(describeError(err));
    }
    setBusy(false);
    await onRetried();
  };

  return (
    <section aria-labelledby="outcome-heading" className="panel wide">
      <h2 id="outcome-heading">{status === "rejected" ? "Decision" : "Delivery"}</h2>
      {status === "rejected" && (
        <p data-testid="rejected-notice" className="notice notice-neutral">
          The proposal was rejected. No tasks were created.
        </p>
      )}
      {status === "resuming" && <p>Applying the decision...</p>}
      {status === "delivering" && (
        <p>
          Creating tasks (delivery attempt {run.delivery_attempt})...
        </p>
      )}
      {status === "delivery_failed" && (
        <div className="notice notice-error">
          <p data-testid="delivery-state">
            Delivery failed on attempt {run.delivery_attempt}
            {run.failure_reason ? ` (${run.failure_reason})` : ""}. Retrying is safe: every record
            uses the same idempotency key, so nothing is created twice.
          </p>
          <button type="button" className="primary" disabled={busy} onClick={() => void retry()}>
            {busy ? "Retrying..." : "Retry delivery"}
          </button>
        </div>
      )}
      {error && (
        <p role="alert" className="notice notice-error">
          {error}
        </p>
      )}
      {run.proposal && status !== "rejected" && (
        <p className="muted">
          Approved version {run.proposal.version}: {formatAmount(run.proposal.total_hours)} hours,{" "}
          {formatAmount(run.proposal.total_usd)} USD
          {run.proposal.advisory_override ? " (approved over advisory flags)" : ""}.
        </p>
      )}
      {status === "completed" && (
        <>
          <TaskRefs refs={run.task_refs} />
          <p>
            <a href={api.mockPagePath(run.run_id)} data-testid="mock-link">
              Open the mock Jira and CRM payloads for this run
            </a>
          </p>
        </>
      )}
    </section>
  );
}

function TaskRefs({ refs }: { refs: TaskRef[] }) {
  if (refs.length === 0) {
    return null;
  }
  return (
    <table className="data-table compact" data-testid="task-refs">
      <caption>Created records</caption>
      <thead>
        <tr>
          <th scope="col">Record</th>
          <th scope="col">Item</th>
          <th scope="col">External id</th>
        </tr>
      </thead>
      <tbody>
        {refs.map((ref) => (
          <tr key={`${ref.target}:${ref.item_id}`} data-target={ref.target}>
            <td>{TARGET_LABELS[ref.target] ?? ref.target}</td>
            <td>{ref.item_id}</td>
            <td>
              <code data-testid="task-ref">{ref.external_id}</code>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
