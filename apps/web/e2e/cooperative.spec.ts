import { expect, test } from '@playwright/test';

test.skip(process.env.AGENTLABYRINTH_E2E_SQLITE !== '1', 'Requires an isolated SQLite test server');

test('animates the coordinator for confirmed team turns', async ({ page }, testInfo) => {
  await page.goto('/gridworld/cooperative');
  await page.getByRole('radio', { name: '替代批次协商', exact: true }).check();
  await page.getByRole('button', { name: '开始冷链对照' }).click();
  const replay = page.getByRole('region', { name: '协作回放' });
  const canvas = replay.locator('.warehouse-stage canvas');
  await expect(canvas).toHaveAttribute('data-coordinator-clip', 'Idle');
  await expect(replay.locator('figcaption')).toContainText('林德薇恩 · 协调员');
  await replay.getByRole('slider').press('Home');
  const next = replay.getByRole('button', { name: '下一回合' });
  for (const clip of ['Read', 'Idle', 'Brief', 'Idle', 'Approve']) {
    await next.click();
    if (clip === 'Read') await expect(canvas).toHaveAttribute('data-coordinator-clip', 'Walk');
    await expect(canvas).toHaveAttribute('data-coordinator-clip', clip);
    await expect(canvas).toHaveAttribute('data-phase', 'settled');
  }
  await canvas.screenshot({ path: testInfo.outputPath('team-warehouse.png') });
  await replay.getByRole('radio', { name: '单 Agent', exact: true }).check();
  await expect(canvas).toHaveAttribute('data-coordinator-clip', '');
  await expect(replay.locator('figcaption')).not.toContainText('林德薇恩');
});

test('runs and replays a saved cold-chain comparison through the product UI', async ({ page }) => {
  const writes: string[] = [];
  page.on('request', request => {
    if (request.method() === 'POST') writes.push(new URL(request.url()).pathname);
  });
  await page.goto('/');
  const workspaces = page.getByRole('navigation', { name: '工作区导航' });
  await expect(workspaces.getByRole('button', { name: '协作实验', exact: true })).toHaveCount(0);
  await workspaces.getByRole('button', { name: 'GridWorld', exact: true }).click();
  const modes = page.getByRole('navigation', { name: 'GridWorld 模式' });
  await modes.getByRole('button', { name: '协作任务', exact: true }).click();
  await expect(page).toHaveURL(/\/gridworld\/cooperative$/);
  await expect(workspaces.getByRole('button', { name: 'GridWorld', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: '开始运行 Episode', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: '开始冷链对照' }).click();
  await expect(page.getByRole('status').filter({ hasText: '已结束 · 保存版本' })).toBeVisible();
  const result = page.getByRole('region', { name: '冷链对照结果' });
  await expect(result.getByRole('cell', { name: '通过', exact: true })).toHaveCount(2);
  await expect(result.getByRole('row', { name: /已送达消息/ }).getByRole('cell')).toHaveText(['0', '1', '+1']);
  const comparisonUrl = page.url();

  const replay = page.getByRole('region', { name: '协作回放' });
  await replay.getByRole('group', { name: '回放组别', exact: true }).getByRole('radio', { name: '双 Agent', exact: true }).check();
  await expect(replay.getByText(/LOT-B · 2 件/)).toBeVisible();
  await expect(replay.getByText('协调员 → 执行员 · 简报已送达')).toBeVisible();
  await replay.getByRole('button', { name: '上一回合' }).click();
  await expect(replay.getByText(/LOT-B · 5 件/)).toBeVisible();
  await replay.getByRole('group', { name: '回放视角', exact: true }).getByRole('radio', { name: '执行员', exact: true }).check();
  await expect(replay.getByText('收到简报', { exact: true })).toBeVisible();
  await replay.getByRole('button', { name: '上一回合' }).click();
  await expect(replay.getByText('收到简报', { exact: true })).toHaveCount(0);
  await expect(replay.getByText('第 2 轮', { exact: true })).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(page).toHaveURL(comparisonUrl);
  await expect(result.getByRole('cell', { name: '通过', exact: true })).toHaveCount(2);
  expect(await page.locator('body').evaluate(body => body.scrollWidth)).toBeLessThanOrEqual(390);
  await modes.getByRole('button', { name: '单人迷宫', exact: true }).click();
  await expect(page).toHaveURL(/\/gridworld$/);
  await page.goBack();
  await expect(page).toHaveURL(comparisonUrl);
  await expect(result.getByRole('cell', { name: '通过', exact: true })).toHaveCount(2);

  const legacyUrl = new URL(comparisonUrl);
  legacyUrl.pathname = '/cooperative';
  await page.goto(legacyUrl.toString());
  await expect(page).toHaveURL(comparisonUrl);
  await expect(result.getByRole('cell', { name: '通过', exact: true })).toHaveCount(2);
  expect(writes).toEqual(['/api/v1/cooperative-comparisons']);
});

test('plays the confirmed substitution messages and commits stock only at handoff', async ({ page }) => {
  const writes: string[] = [];
  page.on('request', request => { if (request.method() === 'POST') writes.push(request.url()); });
  await page.goto('/gridworld/cooperative');
  await page.getByRole('group', { name: '协作关卡', exact: true }).getByRole('radio', { name: '替代批次协商', exact: true }).check();
  await page.getByRole('button', { name: '开始冷链对照' }).click();
  await expect(page.getByText(/已结束 · 保存版本/)).toBeVisible();
  await page.reload();
  const replay = page.getByRole('region', { name: '协作回放' });
  await replay.getByRole('group', { name: '回放组别', exact: true }).getByRole('radio', { name: '双 Agent', exact: true }).check();
  await expect(replay.getByText(/LOT-C · 1 件/)).toBeVisible();
  await replay.getByRole('button', { name: '播放回合' }).click();
  await expect(replay.getByText('第 0 轮 · 等待执行')).toBeVisible();
  await expect(replay.getByText('执行员 → 协调员 · 替代提案已送达')).toBeVisible();
  await replay.getByRole('button', { name: '暂停播放' }).click();
  await expect(replay.getByText(/LOT-C · 4 件/)).toBeVisible();
  await expect(replay.getByText('协调员 → 执行员 · 替代批准已送达')).toHaveCount(0);
  await replay.getByRole('group', { name: '回放视角', exact: true }).getByRole('radio', { name: '协调员', exact: true }).check();
  await expect(replay.getByText('收到替代提案', { exact: true })).toBeVisible();
  await replay.getByRole('group', { name: '回放视角', exact: true }).getByRole('radio', { name: '执行员', exact: true }).check();
  await expect(replay.getByText('收到替代批准', { exact: true })).toHaveCount(0);
  await replay.getByRole('button', { name: '下一回合' }).click();
  await expect(replay.getByText('收到替代批准', { exact: true })).toBeVisible();
  await replay.getByRole('group', { name: '回放视角', exact: true }).getByRole('radio', { name: '观察者', exact: true }).check();
  await expect(replay.getByText(/LOT-C · 4 件/)).toBeVisible();
  await expect(replay.locator('.warehouse-stage canvas')).toHaveAttribute('data-phase', 'settled');
  await replay.getByRole('button', { name: '下一回合' }).click();
  await expect(replay.getByText('已交接 LOT-C · 3 件')).toBeVisible();
  await expect(replay.getByText(/LOT-C · 1 件/)).toBeVisible();
  const canvas = replay.locator('.warehouse-stage canvas');
  await expect(canvas).toHaveAttribute('data-phase', 'carrying');
  await expect(canvas).toHaveAttribute('data-clip', 'Walk');
  const movingX = Number(await canvas.getAttribute('data-worker-x'));
  expect(movingX).toBeGreaterThan(0);
  expect(movingX).toBeLessThan(3.36);
  await expect(canvas).toHaveAttribute('data-phase', 'settled');
  await expect(canvas).toHaveAttribute('data-dock', '3');
  await replay.getByRole('button', { name: '上一回合' }).click();
  await expect(canvas).toHaveAttribute('data-shelf', '4');
  await expect(canvas).toHaveAttribute('data-dock', '0');
  await replay.getByRole('radio', { name: '二维示意' }).check();
  await expect(canvas).toHaveCount(0);
  await page.route('**/cold-chain-warehouse.glb', route => route.abort());
  await replay.getByRole('radio', { name: '三维仓库' }).check();
  await expect(replay.getByRole('radio', { name: '二维示意' })).toBeChecked();
  await expect(replay.getByText(/三维仓库暂时无法显示/)).toBeVisible();
  await expect(replay.getByText(/LOT-C · 4 件/)).toBeVisible();
  expect(writes).toHaveLength(1);
});
