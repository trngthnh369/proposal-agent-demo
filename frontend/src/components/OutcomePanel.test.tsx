import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { jsonResponse, runView } from "../test-fixtures";
import { OutcomePanel } from "./OutcomePanel";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("OutcomePanel", () => {
  it("should retry delivery with a JSON POST when delivery failed", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse(202, { run_id: "r1", status: "delivering", delivery_attempt: 2 }));
    vi.stubGlobal("fetch", fetchMock);
    const onRetried = vi.fn();
    const run = runView({ status: "delivery_failed", delivery_attempt: 1, failure_reason: "delivery_error" });
    render(<OutcomePanel run={run} onRetried={onRetried} />);
    expect(screen.getByTestId("delivery-state")).toHaveTextContent("Delivery failed on attempt 1 (delivery_error)");
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry delivery" }));
    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(path).toBe(`/api/runs/${run.run_id}/retry-delivery`);
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
    expect(init.body).toBe("{}");
    expect(onRetried).toHaveBeenCalledOnce();
  });

  it("should show the error when the retry is refused", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse(409, { error: "run_not_delivery_failed", status: "delivering" })),
    );
    render(<OutcomePanel run={runView({ status: "delivery_failed" })} onRetried={vi.fn()} />);
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry delivery" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not in a failed state");
  });

  it("should list the task references and link the filtered mock page when completed", () => {
    const run = runView({
      status: "completed",
      task_refs: [
        { target: "epic", item_id: "epic", external_id: "PA-1" },
        { target: "issue", item_id: "S1", external_id: "PA-2" },
        { target: "deal", item_id: "deal", external_id: "DEAL-1" },
      ],
    });
    render(<OutcomePanel run={run} onRetried={vi.fn()} />);
    expect(screen.getAllByTestId("task-ref").map((el) => el.textContent)).toEqual(["PA-1", "PA-2", "DEAL-1"]);
    expect(screen.getByTestId("mock-link")).toHaveAttribute("href", `/mock/?run_id=${run.run_id}`);
    expect(screen.queryByRole("button", { name: "Retry delivery" })).toBeNull();
  });
});
