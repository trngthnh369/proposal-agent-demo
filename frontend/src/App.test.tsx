import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";

function mockFetch(status: number, body: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status })),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("App", () => {
  it("should show the mode badge when the API is healthy", async () => {
    mockFetch(200, { status: "ok", mode: "mock", db: "ok" });
    render(<App />);
    expect(await screen.findByTestId("mode-badge")).toHaveTextContent("Mock mode");
    expect(screen.getByRole("status")).toHaveTextContent("database connected");
  });

  it("should report an unreachable database when the API answers 503", async () => {
    mockFetch(503, { status: "degraded", mode: "mock", db: "error" });
    render(<App />);
    expect(await screen.findByText(/database unreachable/)).toBeInTheDocument();
  });

  it("should show an alert when the API cannot be reached", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("unreachable");
  });
});
