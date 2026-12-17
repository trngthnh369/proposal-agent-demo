import type { GateResult, Meta, ProposalView, RunView } from "./api/types";

export const META: Meta = {
  mode: "mock",
  embedding_model: "BAAI/bge-small-en-v1.5",
  embedding_revision: "rev",
  corpus_version: "0123456789abcdef",
  app_version: "dev",
  langsmith_enabled: false,
  brief_min_chars: 20,
  brief_max_chars: 20000,
};

export const PROPOSAL: ProposalView = {
  version: 1,
  total_hours: "60.00",
  total_usd: "7200.00",
  advisory_override: false,
  proposal: {
    summary: "Replatform to Shopify Plus.",
    scope_items: [
      { id: "S1", title: "Platform setup", description: "Set up the store." },
      { id: "S2", title: "Data migration", description: "Move products." },
    ],
    line_items: [
      {
        id: "L1",
        scope_item_id: "S1",
        category: "setup",
        description: "Store setup",
        hours: "40.00",
        rate: "120.00",
      },
      {
        id: "L2",
        scope_item_id: "S2",
        category: "migration",
        description: "Product import",
        hours: "20.00",
        rate: "120.00",
      },
    ],
    assumptions: ["Client provides content."],
    risks: [],
    exclusions: ["Paid ads."],
    stated_totals: { total_hours: "60.00", total_usd: "7200.00" },
  },
};

export const GATES: GateResult[] = [
  { gate: "has_scope_items", tier: "blocking", label: "Has scope items", passed: true, details: [] },
  {
    gate: "hours_in_library_range",
    tier: "advisory",
    label: "Hours within library range",
    passed: false,
    details: ["Line item L1 (setup): 40.00 hours is outside the library range 10.00-30.00."],
  },
  {
    gate: "line_items_mapped",
    tier: "blocking",
    label: "Line items map to scope items",
    passed: false,
    details: ["Line item L9 references unknown scope item S9."],
  },
];

export function runView(overrides: Partial<RunView> = {}): RunView {
  return {
    run_id: "11111111-1111-4111-8111-111111111111",
    status: "awaiting_review",
    current_version: 1,
    proposal: PROPOSAL,
    gate_results: [],
    retrieval_mode: "vector",
    similar_proposals: [],
    attempts: [],
    task_refs: [],
    delivery_attempt: 0,
    trace_url: null,
    failure_reason: null,
    created_at: "2026-12-17T00:00:00Z",
    updated_at: "2026-12-17T00:00:00Z",
    ...overrides,
  };
}

export function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}
