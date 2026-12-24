import { expect, test } from '@playwright/test';
import { metaSchema, parseApi } from '../src/apiContracts';

test('selecting JD Cloud DeepSeek uses its deployment ID without launching inference', async ({ page, request }) => {
  const meta = parseApi(metaSchema, await (await request.get('/api/v1/meta')).json());
  const id = 'deepseek-v4.1-flash-1214-a';
  const name = 'DeepSeek V4.1 Flash · 京东云 · 可能计费';
  await page.route('**/api/v1/meta', route => route.fulfill({ json: {
    ...meta, models: [...meta.models.filter(m => m.provider !== 'jdcloud'),
      { id, name, provider: 'jdcloud', is_default: false, is_experimental: false, notes: id, scenarios: [] }],
  } }));
  const writes: string[] = [];
  page.on('request', req => { if (req.url().includes('/api/') && req.method() !== 'GET') writes.push(req.url()); });
  await page.goto('/?mode=single');
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  const models = page.locator('#model-select');
  await expect(models).toHaveValue('fake');
  await models.selectOption({ label: name });
  await expect(models).toHaveValue(id);
  await expect(page.locator('.model-note-box')).toContainText(id);
  expect(writes).toEqual([]);
});
