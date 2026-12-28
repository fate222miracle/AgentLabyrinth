import { expect, test } from '@playwright/test';
import { gridWorldExecutionSchema, parseApi } from '../src/apiContracts';

test('GridWorld MCP preserves the confirmed map across refresh and explicit continuation', async ({ page }, testInfo) => {
  const writes: string[] = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/v1/episodes') && request.method() !== 'GET') writes.push(path);
  });

  await page.goto('/gridworld');
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  const transport = page.getByLabel('动作执行方式', { exact: true });
  await expect(transport).toHaveValue('local');
  await transport.selectOption('mcp');
  await page.locator('#gridworld-scenario').selectOption('illegal-action');
  await page.locator('#run-button').click();
  const continueButton = page.getByRole('button', { name: '继续本次运行', exact: true });
  const map = page.getByRole('region', { name: 'Agent 可见地图', exact: true });
  await expect(continueButton).toBeVisible();
  await expect(map).toContainText('3 个环境动作 · 1 次规则拒绝');
  await expect(page.getByLabel('MCP 网络链路')).toContainText('127.0.0.1:8766/mcp');
  await expect(page).toHaveURL(/\/gridworld\/[0-9a-f-]{36}/);
  const savedUrl = page.url();
  const id = new URL(savedUrl).searchParams.get('episode_id');
  expect(id).toBeTruthy();
  await page.screenshot({ path: testInfo.outputPath('gridworld-mcp-interrupted.png') });

  const read = page.waitForResponse(response =>
    new URL(response.url()).pathname === `/api/v1/episodes/${id}/execution`
    && response.request().method() === 'GET',
  );
  await page.reload();
  expect((await read).status()).toBe(200);
  await expect(continueButton).toBeVisible();
  await expect(map).toContainText('3 个环境动作 · 1 次规则拒绝');
  expect(writes).toEqual(['/api/v1/episodes/stream']);
  expect(page.url()).toBe(savedUrl);

  await continueButton.click();
  const replay = page.getByRole('button', { name: '查看保存详情与回放', exact: true });
  await expect(replay).toBeVisible();
  await expect(map).toContainText('9 个环境动作 · 1 次规则拒绝');
  expect(new URL(page.url()).searchParams.get('episode_id')).toBe(id);
  const saved = await page.request.get(`/api/v1/episodes/${id}/execution`);
  const result = parseApi(gridWorldExecutionSchema, await saved.json());
  expect(result.status).toBe('completed');
  expect(result.artifact?.evaluation.success).toBe(true);
  expect(result.artifact?.episode.model_call_count).toBe(9);
  expect(result.artifact?.episode.tool_call_count).toBe(9);
  await page.screenshot({ path: testInfo.outputPath('gridworld-mcp-completed.png') });
  await replay.click();
  const slider = page.getByRole('slider', { name: '动画进度', exact: true });
  await slider.fill(await slider.getAttribute('max') ?? '0');
  await expect(map).toContainText('9 个环境动作 · 1 次规则拒绝');
  expect(writes).toEqual(['/api/v1/episodes/stream', `/api/v1/episodes/${id}/resume`]);
});
