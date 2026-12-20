import { execFileSync } from "node:child_process";
import path from "node:path";

import { expect, test } from "@playwright/test";

import { firstSample, startRun, watchConsole } from "./helpers";

const ENABLED = process.env.E2E_HARDENING === "1";
const REPO_ROOT = path.resolve(__dirname, "..", "..");
const PROJECT = process.env.HARDENING_PROJECT ?? "proposal-agent-hardening";
const WEB_PORT = process.env.HARDENING_WEB_PORT ?? "18080";

function compose(...args: string[]): string {
  return execFileSync(
    "docker",
    [
      "compose",
      "-p",
      PROJECT,
      "-f",
      path.join(REPO_ROOT, "docker-compose.yml"),
      "-f",
      path.join(REPO_ROOT, "scripts", "compose.hardening.yml"),
      ...args,
    ],
    {
      cwd: REPO_ROOT,
      env: { ...process.env, WEB_PORT },
      encoding: "utf8",
      timeout: 60_000,
    },
  ).trim();
}

function waitPauseReached(timeoutMs = 60_000): void {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const raw = compose(
        "exec",
        "-T",
        "api",
        "python",
        "-c",
        "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/_test/pause', timeout=5).read().decode())",
      );
      if (JSON.parse(raw).reached === true) {
        return;
      }
    } catch {
      // retry until pause hook reports reached
    }
  }
  throw new Error(`pause hook not reached within ${timeoutMs}ms`);
}

test.describe("api restart reconnect (hardening)", () => {
  test.skip(!ENABLED, "set E2E_HARDENING=1 against the hardening compose stack");

  test("reconnects after api kill mid-run and displays completed state", async ({
    page,
    request,
  }) => {
    const consoleErrors = watchConsole(page);
    const sample = await firstSample(request);

    compose(
      "exec",
      "-T",
      "api",
      "python",
      "-c",
      "import urllib.request; req=urllib.request.Request('http://127.0.0.1:8000/_test/pause?point=before_node:draft', method='POST'); assert urllib.request.urlopen(req, timeout=5).status==204",
    );

    await page.goto("/");
    await page.getByLabel(sample.title, { exact: false }).click().catch(async () => {
      await page.getByRole("button", { name: sample.title }).click();
    });
    await page.getByRole("button", { name: "Draft proposal" }).click();
    await expect(page).toHaveURL(/\/runs\/[0-9a-f-]+$/);
    await expect(page.getByTestId("timeline")).toBeVisible();

    waitPauseReached();
    compose("kill", "api");
    compose("start", "api");

    await expect(page.getByTestId("review-panel")).toBeVisible({ timeout: 90_000 });
    await page.getByRole("button", { name: "Approve" }).click();
    await expect(page.getByTestId("run-status")).toHaveText("Completed", { timeout: 60_000 });
    await expect(page.getByTestId("timeline").locator("li").last()).toHaveText("Completed");

    // Clean up helper import reference only if unused; ignore expected 502 console errors during restart.
    void startRun;
    const unexpected = consoleErrors.filter(
      (msg) => !/502|503|504|Failed to fetch|NetworkError|ERR_CONNECTION/i.test(msg),
    );
    expect(unexpected).toEqual([]);
  });
});
