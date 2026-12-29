import { expect, test, type APIRequestContext } from '@playwright/test';
import { episodeResponseSchema, metaSchema, parseApi } from '../src/apiContracts';
import { flowFrames } from '../src/flowFrames';

async function fake(request: APIRequestContext, task: string, config = {}) {
  const response = await request.post('/api/v1/episodes', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'success', task_id: 'order-status-' + task, ...config,
  } });
  expect(response.ok()).toBeTruthy();
  return parseApi(episodeResponseSchema, await response.json());
}

test('MCP filter follows metadata, composes with search, clears preview and never starts a task', async ({ page, request }) => {
  const meta = parseApi(metaSchema, await (await request.get('/api/v1/meta')).json());
  const ids = meta.tasks.filter(task => task.suite !== 'gridworld' && task.supports_mcp).map(task => task.name);
  const posts: string[] = [];
  page.on('request', r => { if (r.method() === 'POST') posts.push(r.url()); });
  await page.goto('/tasks');
  await page.getByRole('button', { name: '查看任务' }).first().click();
  await page.getByLabel('仅看支持 MCP 的任务').press('Space');
  await expect(page.getByLabel('任务详情', { exact: true })).toHaveCount(0);
  const tasks = page.locator('.library-task .task-code');
  await expect(tasks).toHaveText(ids);
  await page.getByLabel('查找任务', { exact: true }).fill('order-status-009');
  await expect(tasks).toHaveText(['order-status-009']);
  await page.getByRole('combobox', { name: '任务来源', exact: true }).selectOption('bfcl_adapted');
  await page.getByRole('button', { name: '清除筛选' }).click();
  await expect(page.getByLabel('仅看支持 MCP 的任务')).not.toBeChecked();
  await page.getByLabel('查找任务', { exact: true }).fill('mcp');
  await expect(tasks).toHaveText(ids);
  expect(posts).toEqual([]);
});

test('007 exposes the injected fault and locates the failed MCP return', async ({ page, request }) => {
  const { artifact } = await fake(request, '007', { tool_transport: 'mcp', fault_profile: 'mcp_disconnect' });
  await page.goto('/runs/' + artifact.episode.episode_id);
  await expect(page.locator('.mcp-network')).toContainText('故障注入 · 不可达端点');
  await expect(page.getByLabel('最终输出')).toContainText('MCP 工具成功 0/1');
  await page.getByRole('button', { name: '定位工具失败' }).click();
  await expect(page.getByLabel('当前阶段摘要')).toBeFocused();
  await expect(page.locator('.mcp-network')).toContainText('远程调用失败');
});

test('009 replay distinguishes successful calls and an incorrect submission, without writes', async ({ page, request }, testInfo) => {
  // Simulated history only. This test does not run a remote model or MCP service.
  const fixture = await fake(request, '009');
  const { artifact } = fixture;
  const answer = 'eligible. Refunds are processed after inspection.';
  artifact.run_config.environment_version = 'tool-lab-mcp-v1';
  for (const { event_type, payload } of artifact.events) {
    if (event_type === 'TOOL_STARTED') payload.transport = payload.name === 'submit_answer' ? 'local' : 'mcp';
    if (event_type === 'TOOL_CALL_PROPOSED' && payload.name === 'submit_answer') {
      payload.arguments = { answer, evidence: ['document:DOC-009'] };
    }
  }
  artifact.episode.final_state.submission = { answer, evidence: ['document:DOC-009'] };
  artifact.episode.termination_reason = 'FAILED';
  artifact.episode.detail = 'submitted';
  artifact.evaluation.success = false;
  artifact.evaluation.reason = "answer_mismatch: got '" + answer + "', expected 'eligible'";
  const id = artifact.episode.episode_id;
  await page.route('**/api/v1/episodes/' + id, route => route.fulfill({ json: fixture }));
  const writes: string[] = [];
  page.on('request', r => { if (r.method() !== 'GET') writes.push(r.url()); });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/runs/' + id);
  const delivery = page.getByLabel('最终输出', { exact: true });
  for (const text of ['MCP 工具成功 2/2', '本地提交成功', '文档已读取', '额外说明', '评测结论：未通过']) {
    await expect(delivery).toContainText(text);
  }
  await expect(page.locator('.mcp-network')).toContainText('端点未记录');
  await delivery.screenshot({ path: testInfo.outputPath('009-delivery.png') });
  const frames = flowFrames(artifact.events, 'tool-lab-mcp-v1');
  await delivery.getByRole('button', { name: /定位 document:DOC-009 的第 .*阅读返回/ }).click();
  const sourceIdx = frames.findIndex(f => f.tool === 'read_document' && f.phase === 'return');
  await expect(page.getByLabel('动画进度')).toHaveValue(String(sourceIdx));
  await delivery.getByRole('button', { name: '定位提交' }).click();
  const idx = frames.findIndex(f => f.tool === 'submit_answer' && f.phase === 'execute');
  await expect(page.getByLabel('动画进度')).toHaveValue(String(idx));
  await page.setViewportSize({ width: 390, height: 844 });
  await delivery.locator('summary').click();
  await expect(delivery.getByText(/评分器版本/)).toContainText('order_status_v1');
  await expect(delivery.getByText(/规则依据/)).toContainText(artifact.evaluation.reason);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(writes).toEqual([]);
});

test('a saved submission with no matching source or evaluator version stays unconfirmed', async ({ page, request }) => {
  const fixture = await fake(request, '001');
  const { artifact } = fixture;
  const id = artifact.episode.episode_id;
  delete artifact.evaluation.evaluator_version;
  artifact.episode.final_state.submission = { answer: 'shipped', evidence: ['unknown'] };
  artifact.evaluation.success = false;
  artifact.evaluation.reason = 'evidence_mismatch';
  artifact.episode.termination_reason = 'FAILED';
  await page.route('**/api/v1/episodes/' + id, route => route.fulfill({ json: fixture }));
  const posts: string[] = [];
  page.on('request', r => { if (r.method() === 'POST') posts.push(r.url()); });
  await page.goto('/runs/' + id);
  const delivery = page.getByLabel('最终输出', { exact: true });
  await expect(delivery).toContainText('来源未确认');
  await expect(delivery.getByRole('button', { name: /定位 unknown/ })).toHaveCount(0);
  await delivery.locator('summary').click();
  await expect(delivery).toContainText('评分器版本 · 未记录 · 仅展示原判定');
  await expect(delivery).toContainText('evidence_mismatch');
  expect(posts).toEqual([]);
});

test('011 first-pass validation shows enabled recovery without claiming a rescue', async ({ page, request }) => {
  const { artifact } = await fake(request, '011', { runtime_strategy: 'handwritten_recovery' });
  await page.goto('/runs/' + artifact.episode.episode_id);
  await expect(page.getByLabel('最终输出')).toContainText('已启用纠错 · 触发 0 次');
  const retried = await fake(request, '001', {
    runtime_strategy: 'handwritten_recovery', scenario: 'invalid-then-success',
  });
  await page.goto('/runs/' + retried.artifact.episode.episode_id);
  await expect(page.getByLabel('最终输出')).toContainText('已启用纠错 · 触发 1 次');
});
