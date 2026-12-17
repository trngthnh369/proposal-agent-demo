import { afterEach, describe, expect, it, vi } from "vitest";

import { jsonResponse } from "../test-fixtures";
import { buildReviewRequest, submitReview, type ReviewInput } from "./review";

const INPUT: ReviewInput = {
  runId: "r1",
  expectedVersion: 2,
  decision: "approve",
  edits: null,
  advisoryOverride: false,
};

function bodies(fetchMock: ReturnType<typeof vi.fn>): Record<string, unknown>[] {
  return fetchMock.mock.calls.map(
    (call) => JSON.parse((call[1] as RequestInit).body as string) as Record<string, unknown>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("submitReview", () => {
  it("should reuse one submission id across transport retries of one click", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("network down"))
      .mockResolvedValueOnce(new Response("", { status: 503 }))
      .mockResolvedValueOnce(
        jsonResponse(200, { run_id: "r1", decision_id: "d", submission_id: "sub-123456", decision: "approve", advisory_override: false, version: 2, status: "resuming" }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const outcome = await submitReview(INPUT, {
      submissionId: "sub-123456",
      retryDelaysMs: [0, 0, 0],
    });
    expect(outcome.kind).toBe("accepted");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(new Set(bodies(fetchMock).map((b) => b.submission_id))).toEqual(new Set(["sub-123456"]));
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
  });

  it("should give up with a message when every retry fails", async () => {
    const fetchMock = vi.fn().mockRejectedValue(new TypeError("network down"));
    vi.stubGlobal("fetch", fetchMock);
    const outcome = await submitReview(INPUT, { submissionId: "sub-123456", retryDelaysMs: [0] });
    expect(outcome).toEqual({ kind: "failed", message: "The API could not be reached. Try again." });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("should not retry when the API answers a 409", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(409, { error: "run_not_awaiting_review_at_expected_version", status: "awaiting_review", current_version: 3 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const outcome = await submitReview(INPUT, { submissionId: "sub-123456", retryDelaysMs: [0] });
    expect(outcome).toEqual({ kind: "stale", status: "awaiting_review", currentVersion: 3 });
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

describe("buildReviewRequest", () => {
  it("should drop edits and the override when the decision is reject", () => {
    const request = buildReviewRequest(
      {
        ...INPUT,
        decision: "reject",
        advisoryOverride: true,
        edits: { summary: "x", scope_items: [], line_items: [], assumptions: [], risks: [], exclusions: [] },
      },
      "sub-123456",
    );
    expect(request).toEqual({
      expected_version: 2,
      submission_id: "sub-123456",
      decision: "reject",
      advisory_override: false,
    });
  });
});
