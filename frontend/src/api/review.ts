import { api } from "./client";
import type { ErrorBody, GateResult, ProposalEdit, ReviewAccepted, ReviewRequest } from "./types";

/** Statuses that mean "the request may not have been processed": retried with the same id. */
const TRANSIENT_STATUSES = new Set([502, 503, 504]);
const DEFAULT_RETRY_DELAYS_MS = [400, 1000, 2000];

export type ReviewOutcome =
  | { kind: "accepted"; body: ReviewAccepted }
  | { kind: "blocking"; gateResults: GateResult[] }
  | { kind: "advisory"; advisoryResults: GateResult[] }
  | { kind: "stale"; status: string | null; currentVersion: number | null }
  | { kind: "conflict"; error: string }
  | { kind: "invalid"; error: string }
  | { kind: "failed"; message: string };

export type ReviewInput = {
  runId: string;
  expectedVersion: number;
  decision: "approve" | "reject";
  edits: ProposalEdit | null;
  advisoryOverride: boolean;
};

export type ReviewOptions = {
  /** One id per user action; reused for every transport retry of that action (CC2). */
  submissionId: string;
  retryDelaysMs?: number[];
  sleep?: (ms: number) => Promise<void>;
};

/** A fresh submission id for one user action; matches `^[A-Za-z0-9_-]{8,64}$`. */
export function newSubmissionId(): string {
  return crypto.randomUUID();
}

export function buildReviewRequest(input: ReviewInput, submissionId: string): ReviewRequest {
  const request: ReviewRequest = {
    expected_version: input.expectedVersion,
    submission_id: submissionId,
    decision: input.decision,
    advisory_override: input.decision === "approve" && input.advisoryOverride,
  };
  // A reject never carries edits (the API answers 422), an unedited approve sends none.
  if (input.decision === "approve" && input.edits) {
    request.edits = input.edits;
  }
  return request;
}

function asGateResults(value: unknown): GateResult[] {
  return Array.isArray(value) ? (value as GateResult[]) : [];
}

function classify(status: number, body: ErrorBody | ReviewAccepted | null): ReviewOutcome {
  if (status === 200 && body && !("error" in body)) {
    return { kind: "accepted", body: body as ReviewAccepted };
  }
  const error = body && "error" in body ? body : null;
  const code = typeof error?.error === "string" ? error.error : "";
  if (status === 409) {
    if (code === "blocking_gates_failed") {
      return { kind: "blocking", gateResults: asGateResults(error?.gate_results) };
    }
    if (code === "advisory_override_required") {
      return { kind: "advisory", advisoryResults: asGateResults(error?.advisory_results) };
    }
    if (code === "run_not_awaiting_review_at_expected_version") {
      return {
        kind: "stale",
        status: typeof error?.status === "string" ? error.status : null,
        currentVersion: typeof error?.current_version === "number" ? error.current_version : null,
      };
    }
    return { kind: "conflict", error: code || "conflict" };
  }
  if (status === 422) {
    return { kind: "invalid", error: code || "validation_error" };
  }
  return { kind: "failed", message: `The API answered HTTP ${status}.` };
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * Submit one review decision. Network errors and 502/503/504 are retried with the SAME
 * submission id, so a request that reached the API before the connection dropped is
 * answered from the stored decision (replay) instead of a second claim.
 */
export async function submitReview(
  input: ReviewInput,
  options: ReviewOptions,
): Promise<ReviewOutcome> {
  const delays = options.retryDelaysMs ?? DEFAULT_RETRY_DELAYS_MS;
  const sleep = options.sleep ?? defaultSleep;
  const body = JSON.stringify(buildReviewRequest(input, options.submissionId));
  for (let attempt = 0; ; attempt += 1) {
    let response: Response | null;
    try {
      response = await fetch(api.reviewPath(input.runId), {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body,
      });
    } catch {
      response = null;
    }
    if (response && !TRANSIENT_STATUSES.has(response.status)) {
      let parsed: ErrorBody | ReviewAccepted | null;
      try {
        parsed = (await response.json()) as ErrorBody | ReviewAccepted;
      } catch {
        parsed = null;
      }
      return classify(response.status, parsed);
    }
    const delay = delays[attempt];
    if (delay === undefined) {
      return {
        kind: "failed",
        message: response
          ? `The API answered HTTP ${response.status}. Try again.`
          : "The API could not be reached. Try again.",
      };
    }
    await sleep(delay);
  }
}
