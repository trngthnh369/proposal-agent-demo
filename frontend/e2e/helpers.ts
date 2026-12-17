import { expect, type APIRequestContext, type Page } from "@playwright/test";

export type Sample = { id: string; title: string; text: string };
export type Band = { lineId: string; category: string; p10: number; p90: number };

type RunView = {
  run_id: string;
  status: string;
  gate_results: { gate: string; passed: boolean; details: string[] }[];
  task_refs: { target: string; item_id: string; external_id: string }[];
  proposal: { version: number; proposal: { scope_items: { id: string }[] } } | null;
};

const JSON_HEADERS = { "Content-Type": "application/json" };

export async function firstSample(request: APIRequestContext): Promise<Sample> {
  const response = await request.get("/api/samples");
  expect(response.ok()).toBeTruthy();
  const samples = (await response.json()) as Sample[];
  const sample = samples[0];
  if (!sample) {
    throw new Error("no sample briefs served");
  }
  return sample;
}

export async function getRun(request: APIRequestContext, runId: string): Promise<RunView> {
  const response = await request.get(`/api/runs/${runId}`);
  expect(response.ok()).toBeTruthy();
  return (await response.json()) as RunView;
}

async function waitForStatus(request: APIRequestContext, runId: string, status: string): Promise<RunView> {
  let run: RunView | null = null;
  await expect
    .poll(async () => {
      run = await getRun(request, runId);
      return run.status;
    }, { timeout: 60_000 })
    .toBe(status);
  return run as unknown as RunView;
}

const BAND_DETAIL =
  /^Line item (\S+) \((\w+)\): [\d,.]+ hours is outside the library range ([\d,.]+)-([\d,.]+)\.$/;
const num = (text: string) => Number(text.replace(/,/g, ""));

/**
 * The library hours band of one drafted line, read through the API: the mock's
 * `hours_out_of_range` fault pushes the first banded line above its band, and the advisory
 * gate names the band. The run is then rejected so it leaves nothing pending. The composer is
 * deterministic, so the same brief without the fault drafts the same line ids.
 */
export async function hoursBand(request: APIRequestContext, brief: string): Promise<Band> {
  const created = await request.post("/api/runs", {
    headers: JSON_HEADERS,
    data: { brief, fault: "hours_out_of_range" },
  });
  expect(created.status()).toBe(202);
  const { run_id: runId } = (await created.json()) as { run_id: string };
  const run = await waitForStatus(request, runId, "awaiting_review");
  const gate = run.gate_results.find((g) => g.gate === "hours_in_library_range");
  const match = gate?.details.map((d) => BAND_DETAIL.exec(d)).find(Boolean);
  if (!match?.[1] || !match[2] || !match[3] || !match[4]) {
    throw new Error(`no hours band in ${JSON.stringify(gate)}`);
  }
  const rejected = await request.post(`/api/runs/${runId}/review`, {
    headers: JSON_HEADERS,
    data: {
      expected_version: run.proposal?.version ?? 1,
      submission_id: `e2e-band-${runId.slice(0, 8)}`,
      decision: "reject",
    },
  });
  expect(rejected.status()).toBe(200);
  return { lineId: match[1], category: match[2], p10: num(match[3]), p90: num(match[4]) };
}

/** A value inside the band, different from `avoid`, with two decimals at most. */
export function inBand(band: Band, avoid?: string): string {
  const pick = (fraction: number) => (band.p10 + (band.p90 - band.p10) * fraction).toFixed(2);
  const middle = pick(0.5);
  return avoid !== undefined && Number(avoid) === Number(middle) ? pick(0.25) : middle;
}

/** Collects console errors and uncaught page errors for a "no console errors" assertion. */
export function watchConsole(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      errors.push(message.text());
    }
  });
  page.on("pageerror", (error) => errors.push(error.message));
  return errors;
}

/** Start a run from the brief page with the first sample and an optional demo fault. */
export async function startRun(page: Page, sample: Sample, faultLabel?: string): Promise<string> {
  await page.goto("/");
  await expect(page.getByTestId("mode-badge")).toHaveText("Mock mode");
  await page.getByLabel("Sample brief").selectOption({ label: sample.title });
  await expect(page.getByLabel("Client brief")).toHaveValue(sample.text);
  if (faultLabel) {
    await page.getByLabel("Demo fault (mock mode only)").selectOption({ label: faultLabel });
  }
  await page.getByRole("button", { name: "Draft proposal" }).click();
  await page.waitForURL(/\/runs\/[0-9a-f-]{36}$/);
  const runId = new URL(page.url()).pathname.split("/").pop();
  if (!runId) {
    throw new Error("no run id in the URL");
  }
  return runId;
}
