import { expect, test } from '@playwright/test';
import { metaSchema, parseApi } from '../src/apiContracts';

test('missing Java subset leaves other tasks usable and a read-only refresh restores the source', async ({ page, request }) => {
  const meta = parseApi(metaSchema, await (await request.get('/api/v1/meta')).json());
  const java = meta.tasks.filter(task => task.suite === 'bfcl_java_adapted');
  expect(java.length).toBeGreaterThan(0);
  let restored = false;
  const writes: string[] = [];
  page.on('request', r => { if (r.method() === 'POST') writes.push(r.url()); });
  await page.route('**/api/v1/meta', route => route.fulfill({ json: restored ? meta : {
    ...meta, tasks: meta.tasks.filter(task => task.suite !== 'bfcl_java_adapted'),
  } }));
  await page.goto('/tasks');
  const missing = page.getByText(/本次目录未列出 BFCL Java/);
  const source = page.getByRole('combobox', { name: '任务来源', exact: true });
  const option = source.locator('option[value="bfcl_java_adapted"]');
  await expect(missing).toBeVisible();
  await expect(option).toHaveJSProperty('disabled', true);
  await page.getByLabel('查找任务', { exact: true }).fill('order-status-009');
  await expect(page.locator('.library-task .task-code')).toHaveText(['order-status-009']);
  restored = true;
  await page.getByRole('button', { name: '重新读取任务目录' }).click();
  await expect(option).toHaveJSProperty('disabled', false);
  await expect(missing).toHaveCount(0);
  await expect(page.getByLabel('查找任务', { exact: true })).toHaveValue('order-status-009');
  await page.getByLabel('查找任务', { exact: true }).clear();
  await source.selectOption('bfcl_java_adapted');
  await expect(page.locator('.library-task .task-code')).toHaveText(java.map(task => task.name));
  expect(writes).toEqual([]);
});

test('single-run candidates cannot start a batch, partial lineup defers SQLite check to explicit start', async ({ page, request }) => {
  const meta = parseApi(metaSchema, await (await request.get('/api/v1/meta')).json());
  const candidate = { ...meta.models[0], is_default: false, provider: 'deepseek', id: 'example', name: 'DeepSeek' };
  let partial = false;
  await page.route('**/api/v1/meta', route => route.fulfill({ json: {
    ...meta, models: [...meta.models.filter(model => model.provider === 'fake'), candidate,
      { ...candidate, provider: 'aihubmix', id: partial ? 'coding-minimax-m3-free' : 'unrelated' }],
  } }));
  let posts = 0;
  await page.route('**/api/v1/gridworld-batches', route => {
    if (route.request().method() === 'GET') {
      return route.fulfill({ json: { schema_version: '1.0', items: [], skipped_count: 1 } });
    }
    posts++;
    return route.fulfill({ status: 400, json: { schema_version: '1.0', request_id: crypto.randomUUID(),
      error_code: 'BAD_REQUEST', message: '四模型批次需要启用 SQLite' } });
  });
  await page.goto('/experiments');
  const panel = page.getByText('同配置四模型批次', { exact: true });
  const start = page.getByRole('button', { name: '启动四模型实测' });
  await panel.click();
  await expect(page.getByText(/没有符合固定名单/)).toBeVisible();
  await expect(page.getByText('1 条批次清单无法读取。')).toBeVisible();
  await expect(start).toBeDisabled();
  partial = true;
  await page.reload();
  await panel.click();
  await expect(page.getByText(/目录匹配 1\/4/)).toBeVisible();
  await expect(start).toBeEnabled();
  expect(posts).toBe(0);
  await start.click();
  await expect(page.getByText('四模型批次需要启用 SQLite')).toBeVisible();
  expect(posts).toBe(1);
});
