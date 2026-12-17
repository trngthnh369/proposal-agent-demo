import { describe, expect, it, vi } from "vitest";

import { followRunEvents, SseParser, type RunEvent } from "./sse";

const encoder = new TextEncoder();

/** A response whose body yields `chunks`, then either ends or errors (a dropped connection). */
function streamResponse(chunks: string[], end: "close" | "drop" = "close"): Response {
  const pending = [...chunks];
  // Pull-based, so the chunks are read before the error (an error discards queued chunks).
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      const chunk = pending.shift();
      if (chunk !== undefined) {
        controller.enqueue(encoder.encode(chunk));
      } else if (end === "drop") {
        controller.error(new TypeError("network connection lost"));
      } else {
        controller.close();
      }
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

const frame = (seq: number, type: string, data: object) =>
  `id: ${seq}\r\nevent: ${type}\r\ndata: ${JSON.stringify(data)}\r\n\r\n`;

function lastEventId(init: RequestInit | undefined): string | undefined {
  return (init?.headers as Record<string, string> | undefined)?.["Last-Event-ID"];
}

async function collect(
  responses: (() => Response | Promise<Response>)[],
): Promise<{ events: RunEvent[]; fetchMock: ReturnType<typeof vi.fn>; reconnects: number }> {
  const events: RunEvent[] = [];
  let reconnects = 0;
  const fetchMock = vi.fn((...args: [RequestInfo | URL, RequestInit?]) => {
    void args;
    const next = responses.shift();
    if (!next) {
      throw new Error("no more responses");
    }
    return Promise.resolve(next());
  });
  await new Promise<void>((resolve) => {
    followRunEvents(
      "/api/runs/r1/events",
      {
        onEvent: (event) => events.push(event),
        onReconnect: () => {
          reconnects += 1;
        },
        onConnection: (state) => {
          if (state === "closed") {
            resolve();
          }
        },
      },
      { fetchImpl: fetchMock as unknown as typeof fetch, sleep: () => Promise.resolve() },
    );
  });
  return { events, fetchMock, reconnects };
}

describe("SseParser", () => {
  it("should parse frames when lines end with CRLF, LF or CR and skip comments", () => {
    const parser = new SseParser();
    const frames = [
      ...parser.push(": ping\r\nid: 1\r\nevent: node_started\r"),
      ...parser.push('\ndata: {"node":"intake"}\r\n\r\n'),
      ...parser.push('id: 2\nevent: node_finished\ndata: {"node":"intake"}\n\n'),
    ];
    expect(frames).toEqual([
      { id: "1", event: "node_started", data: ['{"node":"intake"}'] },
      { id: "2", event: "node_finished", data: ['{"node":"intake"}'] },
    ]);
  });
});

describe("followRunEvents", () => {
  it("should reconnect with Last-Event-ID when the connection drops mid-run", async () => {
    const { events, fetchMock, reconnects } = await collect([
      () =>
        streamResponse(
          [frame(1, "node_started", { node: "intake" }), frame(2, "node_finished", { node: "intake" })],
          "drop",
        ),
      () =>
        streamResponse([
          // The server replays from the id it was given; a repeat is dropped by seq.
          frame(2, "node_finished", { node: "intake" }),
          frame(3, "awaiting_review", { version: 1 }),
          frame(4, "completed", {}),
        ]),
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(lastEventId(fetchMock.mock.calls[0]?.[1])).toBeUndefined();
    expect(lastEventId(fetchMock.mock.calls[1]?.[1])).toBe("2");
    expect(events.map((e) => [e.seq, e.type])).toEqual([
      [1, "node_started"],
      [2, "node_finished"],
      [3, "awaiting_review"],
      [4, "completed"],
    ]);
    expect(reconnects).toBe(1);
  });

  it("should keep retrying when the api answers 502 while it restarts", async () => {
    const { events, fetchMock } = await collect([
      () => streamResponse([frame(1, "node_started", { node: "intake" })], "close"),
      () => new Response("bad gateway", { status: 502 }),
      () => Promise.reject(new TypeError("connection refused")),
      () => streamResponse([frame(2, "failed", { reason: "deadline" })]),
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(lastEventId(fetchMock.mock.calls[3]?.[1])).toBe("1");
    expect(events.map((e) => e.type)).toEqual(["node_started", "failed"]);
  });

  it("should stop without reconnecting when a terminal event arrives", async () => {
    const { fetchMock } = await collect([
      () => streamResponse([frame(1, "rejected", {}), frame(2, "ignored", {})]),
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("should stop when the run does not exist", async () => {
    const onNotFound = vi.fn();
    const fetchMock = vi.fn(() => Promise.resolve(new Response("{}", { status: 404 })));
    await new Promise<void>((resolve) => {
      followRunEvents(
        "/api/runs/missing/events",
        { onEvent: () => undefined, onNotFound, onConnection: (s) => s === "closed" && resolve() },
        { fetchImpl: fetchMock as unknown as typeof fetch },
      );
    });
    expect(onNotFound).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});
