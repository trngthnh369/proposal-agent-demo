import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { jsonResponse, META, runView } from "../test-fixtures";
import { RunPage } from "./RunPage";

const RUN_ID = runView().run_id;
const LEDGER = { run_id: RUN_ID, llm_calls: [], embedding_calls: [], node_totals: [] };
const encoder = new TextEncoder();

/** An event stream the test feeds frame by frame. */
function controlledStream() {
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  return {
    response: new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } }),
    send: (seq: number, type: string, data: object = {}) =>
      controller?.enqueue(encoder.encode(`id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify(data)}\n\n`)),
  };
}

type Handler = () => Response | Promise<Response>;

function stubFetch(handlers: { run: Handler[]; events: Handler }) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      if (path.endsWith("/events")) {
        return Promise.resolve(handlers.events());
      }
      if (path.endsWith("/ledger")) {
        return Promise.resolve(jsonResponse(200, LEDGER));
      }
      const next = handlers.run.shift();
      return next ? Promise.resolve(next()) : Promise.resolve(jsonResponse(200, runView({ status: "completed" })));
    }),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("RunPage", () => {
  it("should keep the newer run view when an older answer arrives late", async () => {
    const stream = controlledStream();
    let releaseOld: (response: Response) => void = () => undefined;
    stubFetch({
      run: [
        () => new Promise<Response>((resolve) => (releaseOld = resolve)),
        () => jsonResponse(200, runView({ status: "awaiting_review" })),
      ],
      events: () => stream.response,
    });
    render(<RunPage runId={RUN_ID} meta={META} />);
    stream.send(1, "node_started", { node: "intake" });
    expect(await screen.findByTestId("run-status")).toHaveTextContent("Awaiting review");
    releaseOld(jsonResponse(200, runView({ status: "running", proposal: null })));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByTestId("run-status")).toHaveTextContent("Awaiting review");
    expect(screen.getByTestId("timeline")).toHaveTextContent("Intake started");
  });

  it("should retry loading the run when the refresh after the terminal event fails", async () => {
    const stream = controlledStream();
    stubFetch({
      run: [
        () => jsonResponse(200, runView({ status: "delivering" })),
        () => new Response("bad gateway", { status: 502 }),
        () => jsonResponse(200, runView({ status: "completed" })),
      ],
      events: () => stream.response,
    });
    render(<RunPage runId={RUN_ID} meta={META} refreshRetryMs={10} />);
    expect(await screen.findByText("Creating tasks")).toBeInTheDocument();
    stream.send(5, "completed");
    expect(await screen.findByText("Completed", { selector: "[data-testid=run-status]" })).toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).toBeNull();
  });
});
