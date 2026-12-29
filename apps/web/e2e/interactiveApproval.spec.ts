import { expect, test } from '@playwright/test';
import { interactiveExecutionSchema, parseApi } from '../src/apiContracts';

for (const decision of ['批准并继续', '拒绝并结束'] as const) {
  test(`normal workbench approval: ${decision}, reload and navigation only read`, async ({ page }, testInfo) => {
    const writes: string[] = [];
    page.on('request', request => { if (request.url().includes('/api/') && request.method() === 'POST') writes.push(new URL(request.url()).pathname); });
    await page.goto('/tasks');
    await page.getByLabel('查找任务', { exact: true }).fill('order-note-approval-001');
    await page.locator('.library-task').getByRole('button', { name: '配置运行 →' }).click();
    await expect(page.getByRole('heading', { name: '核对订单并申请备注', exact: true })).toBeVisible();
    await expect(page.getByLabel('运行模型', { exact: true })).toBeDisabled();
    await page.getByRole('button', { name: '开始运行 Episode', exact: true }).click();
    await expect(page.getByRole('heading', { name: '等待你的决定' })).toBeVisible();
    await expect(page.getByRole('button', { name: decision, exact: true })).toBeVisible();
    await expect(page.locator('.interactive-proposal')).toContainText('订单资料已核对');
    await expect(page.locator('#results-panel')).toHaveCount(0);
    expect(writes).toEqual(['/api/v1/episodes/interactive']);
    const url = page.url();
    await page.reload();
    await expect(page.getByRole('heading', { name: '等待你的决定' })).toBeVisible();
    await page.locator('#tab-tasks').click();
    await page.goBack();
    await expect(page).toHaveURL(url);
    await expect(page.getByRole('button', { name: decision, exact: true })).toBeVisible();
    expect(writes).toHaveLength(1);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.screenshot({ path: testInfo.outputPath(`approval-${width}.png`), fullPage: true });
    }
    await page.getByRole('button', { name: decision, exact: true }).click();
    await expect(page.getByRole('heading', { name: '运行已结束' })).toBeVisible();
    await expect(page.locator('.interactive-result')).toContainText(decision === '批准并继续' ? '备注已批准并写入' : '你拒绝了提议，没有写入备注。');
    const id = new URL(page.url()).searchParams.get('interactive_id');
    const final = parseApi(interactiveExecutionSchema, await (await page.request.get(`/api/v1/episodes/${id}/execution`)).json());
    expect(final.artifact?.evaluation.success).toBe(decision === '批准并继续');
    expect(final.artifact?.episode.model_call_count).toBe(2);
    expect(final.artifact?.episode.tool_call_count).toBe(2);
    expect(writes).toHaveLength(2);
    await page.reload();
    await expect(page.getByRole('heading', { name: '运行已结束' })).toBeVisible();
    expect(writes).toHaveLength(2);
    await expect(page.getByRole('button', { name: '批准并继续', exact: true })).toHaveCount(0);
  });
}


test('normal approval workbench sends an explicitly selected free model', async ({ page }) => {
  const model = 'coding-minimax-m3-free';
  const starts: unknown[] = [];
  await page.route('**/api/v1/meta', async route => {
    const response = await route.fetch();
    const metadata = await response.json();
    metadata.models.push({ id: model, name: 'Coding MiniMax M3 Free', provider: 'aihubmix',
      is_default: false, is_experimental: false, notes: '', scenarios: [] });
    metadata.tasks.find((task: { id: string }) => task.id === 'order-note-approval-001')
      .allowed_model_ids = ['fake', model];
    await route.fulfill({ response, json: metadata });
  });
  await page.route('**/api/v1/episodes/interactive', async route => {
    starts.push(route.request().postDataJSON());
    await route.fulfill({ status: 422, json: { detail: 'Isolated browser test' } });
  });
  await page.goto('/tasks');
  await page.getByLabel('查找任务', { exact: true }).fill('order-note-approval-001');
  await page.locator('.library-task').getByRole('button', { name: '配置运行 →' }).click();
  await page.getByLabel('运行模型', { exact: true }).selectOption(model);
  await expect(page.getByText('点击开始后发起真实模型请求。')).toBeVisible();
  expect(starts).toEqual([]);
  await page.getByRole('button', { name: '开始运行 Episode', exact: true }).click();
  await expect.poll(() => starts).toEqual([
    { schema_version: '1.1', task_id: 'order-note-approval-001', provider: 'aihubmix', model },
  ]);
});
