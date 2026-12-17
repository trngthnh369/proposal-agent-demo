import type { RunEvent } from "../api/sse";

const NODE_LABELS: Record<string, string> = {
  intake: "Intake",
  retrieve: "Retrieve similar proposals",
  draft: "Draft",
  validate: "Validate",
  gates: "Gates",
  review: "Review",
  apply_edits: "Apply edits",
  create_tasks: "Create tasks",
};

function describe(event: RunEvent): string {
  const node = typeof event.data.node === "string" ? event.data.node : "";
  const label = NODE_LABELS[node] ?? node;
  switch (event.type) {
    case "node_started":
      return `${label} started`;
    case "node_finished":
      return `${label} finished`;
    case "attempt_failed":
      return `Draft attempt ${String(event.data.attempt ?? "")} failed validation (${String(
        event.data.error_count ?? 0,
      )} errors), retrying`;
    case "awaiting_review":
      return `Awaiting review (version ${String(event.data.version ?? "")})`;
    case "delivering":
      return "Creating tasks in Jira and the CRM";
    case "tasks_created":
      return `Tasks created (${Array.isArray(event.data.tasks) ? event.data.tasks.length : 0} records)`;
    case "delivery_failed":
      return "Delivery failed";
    case "completed":
      return "Completed";
    case "rejected":
      return "Rejected by the reviewer";
    case "failed":
      return "Run failed";
    default:
      return event.type;
  }
}

interface TimelineProps {
  events: RunEvent[];
}

export function Timeline({ events }: TimelineProps) {
  return (
    <section aria-labelledby="timeline-heading" className="panel">
      <h2 id="timeline-heading">Timeline</h2>
      {events.length === 0 ? (
        <p className="muted">Waiting for the first event...</p>
      ) : (
        <ol className="timeline" aria-live="polite" data-testid="timeline">
          {events.map((event) => (
            <li key={event.seq} className={`timeline-item timeline-${event.type}`}>
              {describe(event)}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
