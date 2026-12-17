import { expect, test } from "@playwright/test";

import { firstSample, getRun, hoursBand, inBand, startRun, watchConsole } from "./helpers";

const SCREENSHOT_DIR = process.env.E2E_SCREENSHOT_DIR;

test("golden path: sample brief, vector retrieval, edit one hour value, approve, mock records", async ({
  page,
  request,
}) => {
  const consoleErrors = watchConsole(page);
  const sample = await firstSample(request);
  const band = await hoursBand(request, sample.text);

  const runId = await startRun(page, sample);
  await expect(page.getByTestId("retrieval-mode")).toHaveAttribute("data-mode", "vector");
  await expect(page.getByTestId("retrieval-mode")).toHaveText("Vector");
  const review = page.getByTestId("review-panel");
  await expect(review).toBeVisible();
  await expect(page.getByTestId("timeline")).toContainText("Awaiting review");

  // Layout check at 390 px: the page itself never scrolls sideways (wide tables scroll inside).
  await page.setViewportSize({ width: 390, height: 844 });
  // Elements sticking out past the viewport, outside the scroll wrappers meant for wide tables.
  const overflowing = await page.evaluate(() => {
    const width = document.documentElement.clientWidth;
    return Array.from(document.querySelectorAll("body *"))
      .filter((el) => !el.closest(".table-scroll") && el.getBoundingClientRect().right > width + 1)
      .map((el) => `${el.tagName.toLowerCase()}.${el.className}`)
      .slice(0, 5);
  });
  expect(overflowing).toEqual([]);
  const pageOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(pageOverflow).toBeLessThanOrEqual(0);
  if (SCREENSHOT_DIR) {
    await page.screenshot({ path: `${SCREENSHOT_DIR}/review-390.png`, fullPage: true });
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  const hours = page.getByLabel(`Hours for line ${band.lineId}`, { exact: true });
  const value = inBand(band, await hours.inputValue());
  await hours.fill(value);
  if (SCREENSHOT_DIR) {
    await page.screenshot({ path: `${SCREENSHOT_DIR}/review-1280.png`, fullPage: true });
  }
  await page.getByRole("button", { name: "Approve with edits" }).click();
  await expect(page.getByTestId("run-status")).toHaveText("Completed", { timeout: 60_000 });
  // The event stream delivers the terminal event too (and then closes).
  await expect(page.getByTestId("timeline")).toContainText("Tasks created");
  await expect(page.getByTestId("timeline").locator("li").last()).toHaveText("Completed");

  // The run's own references: one epic, one issue per approved scope item, one deal.
  const run = await getRun(request, runId);
  const scopeCount = run.proposal?.proposal.scope_items.length ?? 0;
  expect(run.proposal?.version).toBe(2);
  const counts = (target: string) => run.task_refs.filter((ref) => ref.target === target).length;
  expect(scopeCount).toBeGreaterThan(0);
  expect([counts("epic"), counts("issue"), counts("deal")]).toEqual([1, scopeCount, 1]);
  const expectedIds = run.task_refs.map((ref) => ref.external_id).sort();
  await expect(page.getByTestId("task-ref")).toHaveCount(expectedIds.length);
  expect((await page.getByTestId("task-ref").allTextContents()).sort()).toEqual(expectedIds);
  if (SCREENSHOT_DIR) {
    await page.screenshot({ path: `${SCREENSHOT_DIR}/completed-1280.png`, fullPage: true });
    // The README screenshot: the first screen of the completed run.
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: `${SCREENSHOT_DIR}/golden-path.png` });
  }

  // The filtered mock page lists exactly this run's records.
  await page.getByTestId("mock-link").click();
  await expect(page).toHaveURL(`/mock/?run_id=${runId}`);
  const rows = page.locator("table tbody tr");
  await expect(rows).toHaveCount(expectedIds.length);
  const cells = await rows.evaluateAll((trs) =>
    trs.map((tr) => Array.from(tr.querySelectorAll("td")).map((td) => td.textContent ?? "")),
  );
  expect(cells.map((c) => c[0]).sort()).toEqual(expectedIds);
  expect(new Set(cells.map((c) => c[2]))).toEqual(new Set([runId]));
  expect(cells.map((c) => c[1]).sort()).toEqual(run.task_refs.map((ref) => ref.target).sort());

  expect(consoleErrors).toEqual([]);
});
