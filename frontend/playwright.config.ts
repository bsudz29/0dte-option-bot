import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  fullyParallel: false,
  workers: 1,
  timeout: 30000,
  use: {
    baseURL: 'http://127.0.0.1:8099',
    browserName: 'chromium',
    channel: process.env.PW_CHANNEL || undefined,
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
  webServer: {
    command: 'cd .. && PI_LOW_MEMORY=false .venv/bin/python -m uvicorn tests.ui_server:app --host 127.0.0.1 --port 8099',
    url: 'http://127.0.0.1:8099/healthz',
    reuseExistingServer: false,
    timeout: 30000,
  },
});
