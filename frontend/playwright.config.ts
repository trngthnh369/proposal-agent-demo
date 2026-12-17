import { defineConfig, devices } from "@playwright/test";

// Runs against a compose stack that is already up (`docker compose up --build --wait`):
// E2E_BASE_URL points at the published web port (127.0.0.1:8080 by default).
export default defineConfig({
  testDir: "./e2e",
  // One stack, one run queue: the specs run one after another.
  workers: 1,
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 30_000 },
  reporter: process.env.CI
    ? [["list"], ["html", { open: "never" }]]
    : [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:8080",
    viewport: { width: 1280, height: 900 },
    video: "on",
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 900 } } }],
});
