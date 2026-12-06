import { defineConfig, devices } from "@playwright/test";

// Local:  terminal 1 -> `python -m app.scripts.dev_server` (backend, in-memory, seeded)
//         terminal 2 -> `npx playwright test`  (starts Vite, which proxies /api to :8000)
// Stack:  E2E_BASE_URL=https://localhost npx playwright test   (Caddy-served build)
const base = process.env.E2E_BASE_URL ?? "http://localhost:5173";

export default defineConfig({
  testDir: "./e2e",
  timeout: 45_000,
  expect: { timeout: 10_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: { baseURL: base, ignoreHTTPSErrors: true, trace: "retain-on-failure", screenshot: "only-on-failure" },
  // E2E_CHANNEL=msedge|chrome uses an installed browser instead of the downloaded Chromium
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], channel: process.env.E2E_CHANNEL } },
    { name: "mobile", use: { ...devices["Pixel 7"], channel: process.env.E2E_CHANNEL } },
  ],
  webServer: process.env.E2E_BASE_URL
    ? undefined
    : { command: "npm run dev -- --port 5173 --strictPort", url: base, reuseExistingServer: true, timeout: 60_000 },
});
