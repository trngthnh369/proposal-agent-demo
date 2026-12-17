/**
 * Run event stream reader (P6 SSE contract), built on fetch instead of EventSource:
 * - a reconnect sends `Last-Event-ID`, also after an HTTP error such as a 502 while the api
 *   restarts (EventSource gives up for good there, and a new EventSource starts at seq 0);
 * - the stream is closed after a terminal event, so a finished run is not re-polled forever;
 * - events are de-duplicated by their sequence id.
 */

export type RunEvent = { seq: number; type: string; data: Record<string, unknown> };

export const TERMINAL_EVENTS = new Set(["completed", "rejected", "failed"]);

export type StreamHandlers = {
  onEvent: (event: RunEvent) => void;
  /** Called after a reconnect succeeded: state may have changed while disconnected. */
  onReconnect?: () => void;
  /** The connection state, for a small indicator in the UI. */
  onConnection?: (state: "open" | "reconnecting" | "closed") => void;
  /** The run does not exist (404); the stream stops. */
  onNotFound?: () => void;
  /** Checked before a reconnect: true when the run is known to be terminal already. */
  isFinished?: () => boolean;
};

export type StreamOptions = {
  fetchImpl?: typeof fetch;
  retryDelaysMs?: number[];
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
};

const DEFAULT_RETRY_DELAYS_MS = [500, 1000, 2000, 4000, 5000];

type Frame = { id: string | null; event: string; data: string[] };

/** Incremental parser for the text/event-stream format (LF, CRLF or CR line ends). */
export class SseParser {
  private buffer = "";
  private frame: Frame = { id: null, event: "", data: [] };

  push(chunk: string): Frame[] {
    this.buffer += chunk;
    const frames: Frame[] = [];
    for (;;) {
      const match = /\r\n|\r|\n/.exec(this.buffer);
      if (!match) {
        break;
      }
      // A trailing CR may be the first half of CRLF: wait for the next chunk.
      if (match[0] === "\r" && match.index === this.buffer.length - 1) {
        break;
      }
      const line = this.buffer.slice(0, match.index);
      this.buffer = this.buffer.slice(match.index + match[0].length);
      const done = this.line(line);
      if (done) {
        frames.push(done);
      }
    }
    return frames;
  }

  private line(line: string): Frame | null {
    if (line === "") {
      const frame = this.frame;
      this.frame = { id: null, event: "", data: [] };
      return frame.data.length > 0 || frame.event ? frame : null;
    }
    if (line.startsWith(":")) {
      return null; // comment: keepalive ping
    }
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "data") {
      this.frame.data.push(value);
    } else if (field === "event") {
      this.frame.event = value;
    } else if (field === "id") {
      this.frame.id = value;
    }
    return null;
  }
}

function toEvent(frame: Frame): RunEvent | null {
  const seq = frame.id === null ? Number.NaN : Number(frame.id);
  if (!Number.isSafeInteger(seq)) {
    return null;
  }
  let data: Record<string, unknown> = {};
  try {
    const parsed: unknown = JSON.parse(frame.data.join("\n") || "{}");
    if (parsed && typeof parsed === "object") {
      data = parsed as Record<string, unknown>;
    }
  } catch {
    data = {};
  }
  return { seq, type: frame.event || "message", data };
}

function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}

/** Follow a run's events until a terminal event, a 404 or `close()`. */
export function followRunEvents(
  path: string,
  handlers: StreamHandlers,
  options: StreamOptions = {},
): { close: () => void } {
  const controller = new AbortController();
  const signal = controller.signal;
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const delays = options.retryDelaysMs ?? DEFAULT_RETRY_DELAYS_MS;
  const sleep = options.sleep ?? abortableSleep;
  let lastSeq = 0;

  const run = async () => {
    let failures = 0;
    let connected = false;
    while (!signal.aborted) {
      let finished = false;
      try {
        const headers: Record<string, string> = { Accept: "text/event-stream" };
        if (lastSeq > 0) {
          headers["Last-Event-ID"] = String(lastSeq);
        }
        const response = await fetchImpl(path, { headers, signal, cache: "no-store" });
        if (response.status === 404) {
          handlers.onNotFound?.();
          break;
        }
        if (!response.ok || !response.body) {
          throw new Error(`event stream answered HTTP ${response.status}`);
        }
        if (connected) {
          handlers.onReconnect?.();
        }
        connected = true;
        handlers.onConnection?.("open");
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        const parser = new SseParser();
        for (;;) {
          const { value, done } = await reader.read();
          if (done) {
            break;
          }
          for (const frame of parser.push(value)) {
            const event = toEvent(frame);
            if (!event || event.seq <= lastSeq) {
              continue;
            }
            lastSeq = event.seq;
            failures = 0;
            handlers.onEvent(event);
            if (TERMINAL_EVENTS.has(event.type)) {
              finished = true;
            }
          }
          if (finished) {
            await reader.cancel().catch(() => undefined);
            break;
          }
        }
      } catch {
        if (signal.aborted) {
          break;
        }
      }
      if (finished || signal.aborted || handlers.isFinished?.()) {
        break;
      }
      // The stream ended or failed without a terminal event: reconnect after a backoff.
      handlers.onConnection?.("reconnecting");
      const delay = delays[Math.min(failures, delays.length - 1)] ?? 1000;
      failures += 1;
      await sleep(delay, signal);
    }
    handlers.onConnection?.("closed");
  };
  void run();
  return { close: () => controller.abort() };
}
