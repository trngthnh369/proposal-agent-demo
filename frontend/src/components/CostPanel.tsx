import type { Ledger, Meta } from "../api/types";

interface CostPanelProps {
  ledger: Ledger;
  meta: Meta;
  traceUrl: string | null;
}

function usd(value: string | null | undefined, simulated: boolean): string {
  if (value === null || value === undefined) {
    return "unknown";
  }
  const amount = Number(value);
  const text = Number.isFinite(amount) ? `$${amount.toFixed(4)}` : value;
  return simulated ? `${text} (simulated)` : text;
}

/** Per-node tokens, cost and latency from the run's ledger. */
export function CostPanel({ ledger, meta, traceUrl }: CostPanelProps) {
  const simulatedNodes = new Set(ledger.llm_calls.filter((c) => c.simulated).map((c) => c.node));
  const llmTotals = ledger.node_totals.filter((t) => t.group === "llm");
  const embeddingTotals = ledger.node_totals.filter((t) => t.group === "embedding");
  return (
    <section aria-labelledby="cost-heading" className="panel wide">
      <h2 id="cost-heading">Cost and latency</h2>
      {ledger.node_totals.length === 0 ? (
        <p className="muted">No model calls yet.</p>
      ) : (
        <div className="table-scroll">
          <table className="data-table compact" data-testid="cost-table">
            <thead>
              <tr>
                <th scope="col">Node</th>
                <th scope="col" className="num">
                  Calls
                </th>
                <th scope="col" className="num">
                  Input tokens
                </th>
                <th scope="col" className="num">
                  Output tokens
                </th>
                <th scope="col" className="num">
                  Cost
                </th>
                <th scope="col" className="num">
                  Latency
                </th>
              </tr>
            </thead>
            <tbody>
              {llmTotals.map((total) => (
                <tr key={`llm:${total.node}`}>
                  <td>{total.node}</td>
                  <td className="num">{total.calls}</td>
                  <td className="num">{total.input_tokens.toLocaleString("en-US")}</td>
                  <td className="num">{total.output_tokens.toLocaleString("en-US")}</td>
                  <td className="num">
                    {usd(total.cost_usd, meta.mode === "mock" || simulatedNodes.has(total.node))}
                  </td>
                  <td className="num">{total.latency_ms.toLocaleString("en-US")} ms</td>
                </tr>
              ))}
              {embeddingTotals.map((total) => (
                <tr key={`embedding:${total.node}`}>
                  <td>{total.node} (embedding)</td>
                  <td className="num">{total.calls}</td>
                  <td className="num">-</td>
                  <td className="num">-</td>
                  <td className="num">local, no cost</td>
                  <td className="num">{total.latency_ms.toLocaleString("en-US")} ms</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="muted small">
        Embeddings run locally ({meta.embedding_model}). {meta.mode === "mock" ? "Mock mode: model costs are simulated and zero." : ""}
      </p>
      {meta.langsmith_enabled && traceUrl?.startsWith("https://") && (
        <p>
          <a href={traceUrl} target="_blank" rel="noreferrer noopener">
            Open the LangSmith trace
          </a>
        </p>
      )}
    </section>
  );
}
