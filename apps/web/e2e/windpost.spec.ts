import { expect, test } from '@playwright/test';

test.use({ reducedMotion: 'reduce', launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

test('Windpost loads on entry, retries locally and never starts a run', async ({ page }) => {
  test.setTimeout(60_000);
  const writes: string[] = [];
  let downloads = 0;
  page.on('request', request => {
    if (request.url().includes('/api/') && request.method() !== 'GET') writes.push(request.method());
  });
  await page.route(/04_Polar_Relay.*\.glb(?:\?.*)?$/, route => {
    if (route.request().resourceType() !== 'fetch') return route.continue();
    downloads++;
    return downloads === 1 ? route.abort() : route.continue();
  });
  await page.goto('/gridworld');
  const modes = page.getByRole('navigation', { name: 'GridWorld 模式' });
  await expect(modes.getByText('单人迷宫')).toHaveAttribute('aria-pressed', 'true');
  expect(downloads).toBe(0);
  await modes.getByText('风邮岛').click();
  await expect(page).toHaveURL(/\/gridworld\/windpost$/);
  const scene = page.frameLocator('iframe[title="风邮岛三维场景"]');
  await scene.getByText('重新加载').click();
  await expect(scene.getByText('全岛')).toHaveAttribute('aria-pressed', 'true', { timeout: 25_000 });
  await expect(scene.locator('#loading')).toHaveCount(0, { timeout: 25_000 });
  await expect(scene.locator('canvas')).toBeVisible();
  await expect(scene.locator('nav button')).toHaveCount(9);
  await expect(scene.locator('#motion')).toHaveText('播放动效');
  await scene.getByText('灯塔').click();
  await scene.getByText('白昼').click();
  await expect(scene.getByText('灯塔')).toHaveAttribute('aria-pressed', 'true');
  await expect(scene.getByText('白昼')).toHaveAttribute('aria-pressed', 'true');
  expect(downloads).toBe(2);
  await page.goBack();
  await expect(page).toHaveURL(/\/gridworld$/);
  await expect(page.getByTitle('风邮岛三维场景')).toHaveCount(0);
  expect(writes).toEqual([]);
});
