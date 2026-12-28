// Run against the local platform. This creates one saved offline voyage.
const { chromium, expect } = require(require.resolve('@playwright/test', {
  paths: [require('node:path').resolve(process.argv[2] || 'apps/web')],
}));
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({ channel: 'msedge' });
  try {
    const page = await browser.newPage();
    const writes = [];
    let missedRead = false;
    await page.route('**/api/v1/**', async route => {
      const req = route.request();
      if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method())) {
        const allowed = req.method() === 'POST' && req.url().endsWith('/harbor/runs')
          && req.postDataJSON()?.mode === 'offline' && writes.length === 0;
        writes.push(req.url());
        if (!allowed) return route.abort();
      }
      if (!missedRead && req.method() === 'GET' && /\/harbor\/runs\/[\da-f-]{36}$/.test(req.url())) {
        missedRead = true;
        return route.fulfill({ status: 503, body: '' });
      }
      return route.continue();
    });
    await page.goto('http://127.0.0.1:19981/gridworld/harbor');
    await page.getByRole('button', { name: '开始离线演练' }).click();
    const live = page.frameLocator('iframe[src$="/live.html"]');
    await expect(live.locator('#records .entry')).toHaveCount(3, { timeout: 8000 });
    assert.ok(missedRead);
    await expect(live.locator('#clock')).toHaveText(/[123]日·[早午晚]/);
    const result = page.getByRole('heading', { name: /公共船交货 2 \/ 2 艘 · 团队净收益 52 币/ });
    await expect(result).toBeVisible({ timeout: 15000 });
    const savedUrl = page.url();
    const archive = page.frameLocator('iframe[src*="run-"]');
    await expect(archive.locator('#clock')).toHaveText('终账');
    await expect(archive.locator('#tabs button')).toHaveCount(11);
    await page.reload();
    await expect(result).toBeVisible();
    await expect(archive.locator('#toggleWorld')).toHaveText('切换二维地图', { timeout: 20000 });
    await archive.locator('#toggleWorld').click();
    await expect(archive.locator('#worldStatus')).toHaveText('二维地图');
    assert.equal(page.url(), savedUrl);
    assert.equal(writes.length, 1);
    console.log('Verified nine shifts, live reconnect, final ledger, refresh, 3D and 2D:', savedUrl);
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
