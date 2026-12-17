import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// `npm run dev` proxies to a locally running compose stack (web on 127.0.0.1:8080).
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8080",
      "/mock": "http://127.0.0.1:8080",
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test-setup.ts"],
    // Playwright specs live in e2e/ and run against a compose stack, not in Vitest.
    include: ["src/**/*.test.{ts,tsx}"],
    testTimeout: 20_000,
  },
});
