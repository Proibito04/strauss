import { defineConfig } from '@playwright/test';

export default defineConfig({
	testMatch: '**/*.e2e.{ts,js}',
	use: {
		baseURL: 'http://127.0.0.1:18765',
		launchOptions: { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH }
	},
	webServer: {
		command: '../.venv/bin/python ../tests/dashboard_fixture.py',
		url: 'http://127.0.0.1:18765/api/health',
		reuseExistingServer: false
	}
});
