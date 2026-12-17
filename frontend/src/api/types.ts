// Names for the generated OpenAPI schemas (`npm run gen:api` writes `generated/schema.ts`).
import type { components } from "./generated/schema";

type Schemas = components["schemas"];

export type Meta = Schemas["MetaView"];
export type Sample = Schemas["SampleView"];
export type Fault = Schemas["Fault"];
export type RunView = Schemas["RunView"];
export type ProposalView = Schemas["ProposalView"];
export type Proposal = Schemas["Proposal"];
export type ScopeItem = Schemas["ScopeItem"];
export type LineItem = Schemas["LineItem-Output"];
export type Category = Schemas["Category"];
export type GateResult = Schemas["GateResult"];
export type RetrievalMode = Schemas["RetrievalMode"];
export type ReviewRequest = Schemas["ReviewRequest"];
export type ProposalEdit = Schemas["ProposalEdit"];
export type ReviewAccepted = Schemas["ReviewAccepted"];
export type RetryAccepted = Schemas["RetryAccepted"];
export type Ledger = Schemas["LedgerView"];
export type LedgerCall = Schemas["LedgerCall"];
export type NodeTotal = Schemas["NodeTotal"];
export type TaskRef = Schemas["TaskRefView"];

/** Every error answer: a stable `error` code plus code-specific fields (P6 contract). */
export type ErrorBody = { error: string } & Record<string, unknown>;

export const TERMINAL_STATUSES = ["completed", "rejected", "failed"] as const;

export function isTerminal(status: string): boolean {
  return (TERMINAL_STATUSES as readonly string[]).includes(status);
}
