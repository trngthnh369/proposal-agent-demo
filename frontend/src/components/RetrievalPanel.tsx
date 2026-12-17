import type { RetrievalMode, RunView } from "../api/types";

export const RETRIEVAL_LABELS: Record<RetrievalMode, { label: string; hint: string }> = {
  vector: {
    label: "Vector",
    hint: "Local embeddings plus full-text search, fused by rank.",
  },
  lexical_fallback: {
    label: "Lexical fallback",
    hint: "The embedder was unavailable; full-text search only.",
  },
  catalog_baseline: {
    label: "Catalog baseline",
    hint: "No similar proposal matched; estimates come from the service catalog.",
  },
};

interface RetrievalPanelProps {
  run: RunView;
}

export function RetrievalPanel({ run }: RetrievalPanelProps) {
  const mode = run.retrieval_mode ?? null;
  return (
    <section aria-labelledby="retrieval-heading" className="panel">
      <h2 id="retrieval-heading">Retrieval</h2>
      {mode ? (
        <p>
          <span className="muted">Mode </span>
          <span data-testid="retrieval-mode" data-mode={mode} className={`badge mode-${mode}`}>
            {RETRIEVAL_LABELS[mode].label}
          </span>{" "}
          <span className="muted">{RETRIEVAL_LABELS[mode].hint}</span>
        </p>
      ) : (
        <p className="muted">Not retrieved yet.</p>
      )}
      {run.similar_proposals.length > 0 && (
        <table className="data-table compact">
          <caption>Similar past proposals (synthetic)</caption>
          <thead>
            <tr>
              <th scope="col">Client</th>
              <th scope="col">Industry</th>
              <th scope="col" className="num">
                Fused score
              </th>
            </tr>
          </thead>
          <tbody>
            {run.similar_proposals.map((item) => (
              <tr key={item.id}>
                <td>{item.title}</td>
                <td>{item.industry}</td>
                <td className="num">{item.score.toFixed(3)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
