import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { GATES, jsonResponse, PROPOSAL } from "../test-fixtures";
import { ReviewPanel } from "./ReviewPanel";

const ACCEPTED = {
  run_id: "r1",
  decision_id: "d1",
  submission_id: "x",
  decision: "approve",
  advisory_override: false,
  version: 2,
  status: "resuming",
};

function setup(fetchMock: ReturnType<typeof vi.fn>, gateResults = GATES) {
  vi.stubGlobal("fetch", fetchMock);
  const onReload = vi.fn();
  render(
    <ReviewPanel
      runId="r1"
      proposal={PROPOSAL}
      gateResults={gateResults}
      onReload={onReload}
      retryDelaysMs={[0, 0]}
    />,
  );
  return { onReload, user: userEvent.setup() };
}

function sentBodies(fetchMock: ReturnType<typeof vi.fn>): Record<string, unknown>[] {
  return fetchMock.mock.calls.map(
    (call) => JSON.parse((call[1] as RequestInit).body as string) as Record<string, unknown>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ReviewPanel", () => {
  it("should approve without edits when nothing changed", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, ACCEPTED));
    const { user, onReload } = setup(fetchMock);
    await user.click(screen.getByRole("button", { name: "Approve" }));
    const [body] = sentBodies(fetchMock);
    expect(body).toEqual({
      expected_version: 1,
      submission_id: expect.stringMatching(/^[A-Za-z0-9_-]{8,64}$/),
      decision: "approve",
      advisory_override: false,
    });
    expect(onReload).toHaveBeenCalledOnce();
  });

  it("should send edited hours as strings and never send totals", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, ACCEPTED));
    const { user } = setup(fetchMock);
    const hours = screen.getByLabelText("Hours for line L1");
    await user.clear(hours);
    await user.type(hours, "25.5");
    expect(screen.getByTestId("totals")).toHaveTextContent("45.50");
    await user.click(screen.getByRole("button", { name: "Approve with edits" }));
    const [body] = sentBodies(fetchMock);
    const edits = body?.edits as Record<string, unknown>;
    expect(Object.keys(edits).sort()).toEqual(
      ["assumptions", "exclusions", "line_items", "risks", "scope_items", "summary"].sort(),
    );
    expect(JSON.stringify(body)).not.toMatch(/total/);
    const lines = edits.line_items as Record<string, unknown>[];
    expect(lines[0]).toEqual({
      id: "L1",
      scope_item_id: "S1",
      category: "setup",
      description: "Store setup",
      hours: "25.5",
      rate: "120.00",
    });
  });

  it("should add and remove scope items and line items in the edit", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, ACCEPTED));
    const { user } = setup(fetchMock);
    await user.click(screen.getByRole("button", { name: "Remove line L2" }));
    await user.click(screen.getByRole("button", { name: "Remove scope item S2" }));
    await user.click(screen.getByRole("button", { name: "Add scope item" }));
    await user.type(screen.getByLabelText("Title of scope item S-new-1"), "Training");
    await user.type(screen.getByLabelText("Description of scope item S-new-1"), "Staff training.");
    await user.click(screen.getByRole("button", { name: "Add line item" }));
    await user.selectOptions(screen.getByLabelText("Scope item of line L-new-1"), "S-new-1");
    await user.selectOptions(screen.getByLabelText("Category of line L-new-1"), "pm");
    await user.type(screen.getByLabelText("Description of line L-new-1"), "Training sessions");
    await user.type(screen.getByLabelText("Hours for line L-new-1"), "8");
    expect(screen.getAllByTestId("line-item")).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: "Approve with edits" }));
    const edits = sentBodies(fetchMock)[0]?.edits as {
      scope_items: { id: string }[];
      line_items: { id: string; scope_item_id: string; hours: string; rate: string; category: string }[];
    };
    expect(edits.scope_items.map((s) => s.id)).toEqual(["S1", "S-new-1"]);
    expect(edits.line_items.map((l) => [l.id, l.scope_item_id, l.category, l.hours, l.rate])).toEqual([
      ["L1", "S1", "setup", "40.00", "120.00"],
      ["L-new-1", "S-new-1", "pm", "8", "120.00"],
    ]);
  });

  it("should block the approve and mark the field when a new line has no hours", async () => {
    const fetchMock = vi.fn();
    const { user } = setup(fetchMock);
    await user.click(screen.getByRole("button", { name: "Add line item" }));
    await user.click(screen.getByRole("button", { name: "Approve with edits" }));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Hours for line L-new-1")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByTestId("review-message")).toHaveTextContent("Fix the highlighted fields");
  });

  it("should show blocking gates red and advisory flags amber", () => {
    setup(vi.fn());
    const gates = within(screen.getByTestId("gates-current"));
    expect(gates.getByText("Hours within library range").closest("li")).toHaveAttribute("data-state", "advisory");
    expect(gates.getByText("Line items map to scope items").closest("li")).toHaveClass("gate-blocking");
    expect(gates.getByText("Has scope items").closest("li")).toHaveClass("gate-pass");
    expect(gates.getByText(/outside the library range 10.00-30.00/)).toBeInTheDocument();
  });

  it("should send the advisory override when the box is ticked", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, ACCEPTED));
    const { user } = setup(fetchMock);
    await user.click(screen.getByRole("checkbox", { name: /Approve over advisory flags/ }));
    await user.click(screen.getByRole("button", { name: "Approve" }));
    expect(sentBodies(fetchMock)[0]?.advisory_override).toBe(true);
  });

  it("should show the returned advisory results when the override is missing", async () => {
    const flag = GATES[1];
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse(409, { error: "advisory_override_required", advisory_results: [flag] }));
    const { user, onReload } = setup(fetchMock, []);
    await user.click(screen.getByRole("button", { name: "Approve" }));
    const conflict = within(await screen.findByTestId("gates-conflict"));
    expect(conflict.getByText("Hours within library range").closest("li")).toHaveClass("gate-advisory");
    expect(screen.getByTestId("review-message")).toHaveTextContent("tick the override box");
    expect(onReload).not.toHaveBeenCalled();
  });

  it("should show the returned gate results and keep the edits on a blocking 409", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(409, { error: "blocking_gates_failed", gate_results: [GATES[2]] }),
    );
    const { user } = setup(fetchMock, []);
    await user.clear(screen.getByLabelText("Hours for line L1"));
    await user.type(screen.getByLabelText("Hours for line L1"), "33");
    await user.click(screen.getByRole("button", { name: "Approve with edits" }));
    const conflict = within(await screen.findByTestId("gates-conflict"));
    expect(conflict.getByText("Line items map to scope items").closest("li")).toHaveClass("gate-blocking");
    expect(screen.getByLabelText("Hours for line L1")).toHaveValue("33");
  });

  it("should reload the current version with a message on a stale-version 409", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(409, {
        error: "run_not_awaiting_review_at_expected_version",
        status: "awaiting_review",
        current_version: 2,
      }),
    );
    const { user, onReload } = setup(fetchMock);
    await user.click(screen.getByRole("button", { name: "Approve" }));
    expect(onReload).toHaveBeenCalledWith(expect.stringMatching(/current state of the run is shown/));
  });

  it("should reuse the submission id on a transport retry and use a new one for a new click", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("network down"))
      .mockResolvedValueOnce(jsonResponse(409, { error: "advisory_override_required", advisory_results: [] }))
      .mockResolvedValueOnce(jsonResponse(200, ACCEPTED));
    const { user } = setup(fetchMock);
    await user.click(screen.getByRole("button", { name: "Approve" }));
    await screen.findByTestId("review-message");
    await user.click(screen.getByRole("button", { name: "Approve" }));
    const ids = sentBodies(fetchMock).map((b) => b.submission_id);
    expect(ids).toHaveLength(3);
    expect(ids[0]).toBe(ids[1]);
    expect(ids[2]).not.toBe(ids[0]);
  });

  it("should reject without edits", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, { ...ACCEPTED, decision: "reject" }));
    const { user } = setup(fetchMock);
    await user.clear(screen.getByLabelText("Hours for line L1"));
    await user.type(screen.getByLabelText("Hours for line L1"), "1");
    await user.click(screen.getByRole("button", { name: "Reject" }));
    expect(sentBodies(fetchMock)[0]).toEqual({
      expected_version: 1,
      submission_id: expect.any(String),
      decision: "reject",
      advisory_override: false,
    });
  });

  it("should render model text as text, never as markup", () => {
    vi.stubGlobal("fetch", vi.fn());
    const hostile = { ...PROPOSAL, proposal: { ...PROPOSAL.proposal, assumptions: ["<img src=x onerror=alert(1)>"] } };
    const { container } = render(
      <ReviewPanel runId="r1" proposal={hostile} gateResults={[]} onReload={vi.fn()} />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByDisplayValue("<img src=x onerror=alert(1)>")).toBeInTheDocument();
  });
});
