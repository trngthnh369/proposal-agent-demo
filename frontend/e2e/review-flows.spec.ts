import { expect, test } from "@playwright/test";

import { firstSample, getRun, hoursBand, inBand, startRun } from "./helpers";

const EMPTY_DRAFT = "Empty draft (no scope or line items)";

test("empty draft: add a scope item and a mapped line item, then approve", async ({ page, request }) => {
  const sample = await firstSample(request);
  const band = await hoursBand(request, sample.text);
  const runId = await startRun(page, sample, EMPTY_DRAFT);

  await expect(page.getByTestId("review-panel")).toBeVisible();
  const blocking = page.getByTestId("gates-current").locator('[data-gate="has_scope_items"]');
  await expect(blocking).toHaveAttribute("data-state", "blocking");
  await expect(page.getByTestId("line-item")).toHaveCount(0);

  await page.getByRole("button", { name: "Add scope item" }).click();
  await page.getByLabel("Title of scope item S-new-1", { exact: true }).fill("Platform setup");
  await page.getByLabel("Description of scope item S-new-1", { exact: true }).fill("Set up the new store and its settings.");
  await page.getByRole("button", { name: "Add line item" }).click();
  await page.getByLabel("Scope item of line L-new-1", { exact: true }).selectOption("S-new-1");
  await page.getByLabel("Category of line L-new-1", { exact: true }).selectOption(band.category);
  await page.getByLabel("Description of line L-new-1", { exact: true }).fill("Store configuration");
  await page.getByLabel("Hours for line L-new-1", { exact: true }).fill(inBand(band));
  await page.getByLabel("Rate for line L-new-1", { exact: true }).fill("120");
  await page.getByRole("button", { name: "Approve with edits" }).click();

  await expect(page.getByTestId("run-status")).toHaveText("Completed", { timeout: 60_000 });
  const run = await getRun(request, runId);
  expect(run.proposal?.proposal.scope_items.map((s) => s.id)).toEqual(["S-new-1"]);
  expect(run.task_refs.map((ref) => ref.target).sort()).toEqual(["deal", "epic", "issue"]);
});

test("blocked draft: reject it and show the rejected state", async ({ page, request }) => {
  const sample = await firstSample(request);
  const runId = await startRun(page, sample, EMPTY_DRAFT);

  await expect(page.getByTestId("review-panel")).toBeVisible();
  await expect(
    page.getByTestId("gates-current").locator('[data-gate="has_scope_items"]'),
  ).toHaveAttribute("data-state", "blocking");
  await page.getByRole("button", { name: "Reject" }).click();

  await expect(page.getByTestId("run-status")).toHaveText("Rejected", { timeout: 60_000 });
  await expect(page.getByTestId("rejected-notice")).toBeVisible();
  await expect(page.getByTestId("review-panel")).toHaveCount(0);
  await expect(page.getByTestId("timeline")).toContainText("Rejected by the reviewer");
  expect((await getRun(request, runId)).task_refs).toEqual([]);
});
