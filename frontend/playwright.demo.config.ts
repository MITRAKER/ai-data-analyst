import { defineConfig, devices } from "@playwright/test";

import { SCREEN } from "./demo/recording";

/**
 * Records the demo (demo/demo.spec.ts). Run it with scripts/record-demo.sh,
 * or `make demo`, which also make the GIF.
 *
 * Playwright starts the built web UI (e2e/web-server.mts). It talks to the API
 * at DEMO_API_URL, the real one with the real model, which the script starts.
 * Without DEMO_API_URL, Playwright starts e2e/fake-api.mts instead: a dry run
 * that needs no API key, costs nothing, and checks that the demo still works
 * with the web UI as it is now (CI does that on every pull request).
 */
const WEB_PORT = "3200";
const FAKE_API_PORT = "8200";

const realApi = process.env.DEMO_API_URL;

// To use a Chromium that is already installed, instead of the one that
// `npx playwright install chromium` downloads, set PLAYWRIGHT_CHROMIUM to its path.
const executablePath = process.env.PLAYWRIGHT_CHROMIUM;

const fakeApi = {
  command: `node e2e/fake-api.mts ${FAKE_API_PORT}`,
  url: `http://127.0.0.1:${FAKE_API_PORT}/health`,
};

export default defineConfig({
  testDir: "demo",
  outputDir: "test-results/demo",
  forbidOnly: true,
  // The real model may stumble now and then. One more try, then give up:
  // each try asks the question again, and costs its tokens again.
  retries: realApi === undefined ? 0 : 1,
  timeout: 5 * 60_000,
  reporter: "list",
  use: {
    ...devices["Desktop Chrome"],
    viewport: SCREEN,
    deviceScaleFactor: 1,
    baseURL: `http://127.0.0.1:${WEB_PORT}`,
    trace: "off",
    screenshot: "only-on-failure",
    launchOptions: executablePath === undefined ? {} : { executablePath },
  },
  webServer: [
    ...(realApi === undefined ? [fakeApi] : []),
    {
      command: "node e2e/web-server.mts",
      url: `http://127.0.0.1:${WEB_PORT}/api/health`,
      env: {
        PORT: WEB_PORT,
        HOSTNAME: "127.0.0.1",
        BACKEND_URL: realApi ?? `http://127.0.0.1:${FAKE_API_PORT}`,
      },
    },
  ],
});
