export type Health = {
  status: "ok" | "degraded";
  mode: "mock" | "live";
  db: "ok" | "error";
};

export async function fetchHealth(signal?: AbortSignal): Promise<Health> {
  const response = await fetch("/api/healthz", { signal });
  // A 503 still carries a health body (database unreachable).
  if (!response.ok && response.status !== 503) {
    throw new Error(`health check failed: HTTP ${response.status}`);
  }
  return (await response.json()) as Health;
}
