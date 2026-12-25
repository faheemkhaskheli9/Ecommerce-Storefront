const path = require('path');
const { defineConfig } = require('playwright/test');

const root = path.join(__dirname, '..');
const api = 'http://127.0.0.1:8000', web = 'http://127.0.0.1:8788';

module.exports = defineConfig({
  testDir: __dirname,
  workers: 1,
  forbidOnly: !!process.env.CI,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: { baseURL: web, trace: 'retain-on-failure', screenshot: 'only-on-failure' },
  // Always a new database and a new build. A server already on these ports is an error: it could hold real data.
  webServer: [
    {
      command: 'python -c "import pathlib; pathlib.Path(\'e2e.db\').unlink(missing_ok=True)" && alembic upgrade head && uvicorn main:app --port 8000',
      cwd: path.join(root, 'api'),
      url: `${api}/health`,
      env: { DATABASE_URL: 'sqlite:///./e2e.db', ENVIRONMENT: 'development' },
      reuseExistingServer: false,
    },
    {
      command: 'python scripts/build_frontend.py && python -m http.server 8788 --bind 127.0.0.1 --directory dist',
      cwd: root,
      url: `${web}/store.html`,
      env: { MARKETDAY_API_URL: api },
      reuseExistingServer: false,
    },
  ],
});
