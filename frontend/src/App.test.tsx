import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { jsonResponse, META } from "./test-fixtures";

function routeFetch(routes: Record<string, () => Response>) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      const handler = routes[path];
      return handler ? Promise.resolve(handler()) : Promise.reject(new Error(`unexpected ${path}`));
    }),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("App", () => {
  it("should show the mode badge and the fault selector when the API is in mock mode", async () => {
    routeFetch({
      "/api/meta": () => jsonResponse(200, META),
      "/api/samples": () => jsonResponse(200, [{ id: "sample-01", title: "Replatform", text: "x".repeat(30) }]),
    });
    render(<App />);
    expect(await screen.findByTestId("mode-badge")).toHaveTextContent("Mock mode");
    expect(screen.getByLabelText("Demo fault (mock mode only)")).toBeInTheDocument();
    expect(await screen.findByRole("option", { name: "Replatform" })).toBeInTheDocument();
    expect(screen.getByText(/0 \/ 20,000 characters \(at least 20\)/)).toBeInTheDocument();
  });

  it("should hide the fault selector in live mode", async () => {
    routeFetch({
      "/api/meta": () => jsonResponse(200, { ...META, mode: "live" }),
      "/api/samples": () => jsonResponse(200, []),
    });
    render(<App />);
    expect(await screen.findByTestId("mode-badge")).toHaveTextContent("Live mode");
    expect(screen.queryByLabelText("Demo fault (mock mode only)")).toBeNull();
  });

  it("should show an alert when the API cannot be reached", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("unreachable");
  });
});
