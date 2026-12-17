import type {
  ErrorBody,
  Fault,
  Ledger,
  Meta,
  RetryAccepted,
  RunView,
  Sample,
} from "./types";

/** A non-2xx answer from the API, with the parsed error body when there is one. */
export class ApiError extends Error {
  readonly status: number;
  readonly body: ErrorBody | null;

  constructor(status: number, body: ErrorBody | null) {
    super(body ? `HTTP ${status}: ${body.error}` : `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

async function errorBody(response: Response): Promise<ErrorBody | null> {
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && typeof (body as ErrorBody).error === "string") {
      return body as ErrorBody;
    }
  } catch {
    // Not JSON (an nginx error page, for example): the status alone describes it.
  }
  return null;
}

export async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, { signal, headers: { Accept: "application/json" } });
  if (!response.ok) {
    throw new ApiError(response.status, await errorBody(response));
  }
  return (await response.json()) as T;
}

/** Every POST is JSON: the API answers 415 to anything else (P6 guard). */
export async function postJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    throw new ApiError(response.status, await errorBody(response));
  }
  return (await response.json()) as T;
}

const runPath = (runId: string) => `/api/runs/${encodeURIComponent(runId)}`;

export const api = {
  meta: (signal?: AbortSignal) => getJson<Meta>("/api/meta", signal),
  samples: (signal?: AbortSignal) => getJson<Sample[]>("/api/samples", signal),
  createRun: (brief: string, fault: Fault | null) =>
    postJson<{ run_id: string }>("/api/runs", fault ? { brief, fault } : { brief }),
  run: (runId: string, signal?: AbortSignal) => getJson<RunView>(runPath(runId), signal),
  ledger: (runId: string, signal?: AbortSignal) =>
    getJson<Ledger>(`${runPath(runId)}/ledger`, signal),
  retryDelivery: (runId: string) => postJson<RetryAccepted>(`${runPath(runId)}/retry-delivery`, {}),
  eventsPath: (runId: string) => `${runPath(runId)}/events`,
  reviewPath: (runId: string) => `${runPath(runId)}/review`,
  mockPagePath: (runId: string) => `/mock/?run_id=${encodeURIComponent(runId)}`,
};

/** A short, user-facing description of an error code from the API. */
export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    const code = error.body?.error;
    const known: Record<string, string> = {
      brief_too_short: `The brief is too short (at least ${String(error.body?.min_chars ?? 20)} characters).`,
      brief_too_long: `The brief is too long (at most ${String(error.body?.max_chars ?? 20000)} characters).`,
      fault_not_allowed_in_live_mode: "Demo faults are only available in mock mode.",
      run_queue_full: "Too many runs are in progress. Try again in a moment.",
      run_not_found: "This run does not exist.",
      run_not_delivery_failed: "Delivery is not in a failed state any more.",
    };
    if (code && known[code]) {
      return known[code];
    }
    return code ? `The API refused the request (${code}).` : `The API answered HTTP ${error.status}.`;
  }
  return "The API could not be reached.";
}
