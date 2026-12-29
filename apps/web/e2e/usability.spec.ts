import { expect, test } from '@playwright/test';
import { episodeResponseSchema, experimentResponseSchema, parseApi } from '../src/apiContracts';

test('task goals and compact presets are readable without starting a run', async ({ page }, testInfo) => {
  const mutations: string[] = [];
  page.on('request', request => {
    if (request.url().includes('/api/') && request.method() !== 'GET') mutations.push(request.url());
  });
  await page.goto('/?mode=single');
  await expect(page.getByRole('heading', { name: '运行一个 Agent 任务', exact: true })).toBeVisible();
  await expect(page.locator('#config-panel')).toBeHidden();
  await expect(page.locator('#results-panel')).toBeHidden();
  await expect(page.locator('.episode-review-card')).toHaveCount(0);
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  await expect(page.locator('#model-select')).toHaveValue('fake');
  await expect(page.getByLabel('执行舞台准备状态')).toContainText('查询订单状态');
  const stageBefore = await page.locator('.execution-stage').boundingBox();
  await page.getByLabel('搜索任务', { exact: true }).fill('停滞行动');
  const task = page.getByRole('button', { name: /reflection-stale-alias-001/ });
  await expect(task).toContainText('修正停滞行动');
  await task.click();
  await expect(page.locator('#config-panel')).not.toHaveAttribute('open');
  await expect(page.locator('#config-panel')).toBeHidden();
  await expect(page.locator('#single-stage-controls')).toBeFocused();
  await expect(page.getByLabel('执行舞台准备状态')).toContainText('订单查询 · 修正停滞行动');
  const stageAfter = await page.locator('.execution-stage').boundingBox();
  expect(Math.abs(stageAfter!.width - stageBefore!.width)).toBeLessThan(2);
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  await expect(task).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByLabel('搜索任务', { exact: true })).toHaveValue('停滞行动');
  await page.getByLabel('搜索任务', { exact: true }).fill('');
  await page.getByRole('button', { name: '配置退货审核实时演示', exact: true }).click();
  await expect(page.locator('.classroom-scenario.selected')).toContainText('退货审核');
  await expect(page.locator('#config-panel')).toBeHidden();
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  await page.getByLabel('搜索任务', { exact: true }).fill('order-status-001');
  await expect(page.locator('.single-launch-summary')).toContainText('return-evidence-chain-001');
  await expect(page.locator('.single-launch-summary')).toContainText('最多 10 步');
  await page.getByLabel('搜索任务', { exact: true }).fill('');
  await page.locator('#config-panel > summary').click();
  for (const width of [1440, 1280, 768, 390]) {
    await page.setViewportSize({ width, height: 1000 });
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }));
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`workbench-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 1440, height: 1000 });
  if (await page.locator('.classroom-scenarios').getAttribute('open') !== null) await page.locator('.classroom-scenarios > summary').click();
  if (await page.locator('#config-panel').getAttribute('open') !== null) await page.locator('#config-panel > summary').click();
  await expect.poll(() => page.locator('#config-panel').evaluate(node => node.getAnimations({ subtree: true }).length)).toBe(0);
  await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }));
  await page.screenshot({ path: testInfo.outputPath('stage-focused.png') });
  expect(mutations).toEqual([]);
});

test('labelled history accepts Enter and keyboard navigation identifies the workspace', async ({ page, request }) => {
  const episodeResponse = await request.post('/api/v1/episodes', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'success', task_id: 'order-status-001',
  } });
  expect(episodeResponse.ok()).toBeTruthy();
  const episodeValue: unknown = await episodeResponse.json();
  const original = parseApi(episodeResponseSchema, episodeValue).artifact;
  const experimentResponse = await request.post('/api/v1/experiments', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'invalid-then-success', task_ids: ['order-status-001'], seeds: [1],
  } });
  expect(experimentResponse.ok()).toBeTruthy();
  const experimentValue: unknown = await experimentResponse.json();
  const experiment = parseApi(experimentResponseSchema, experimentValue).experiment;
  const mutations: string[] = [];
  page.on('request', (r) => { if (r.url().includes('/api/') && r.method() !== 'GET') mutations.push(r.url()); });
  await page.goto('/?mode=single');
  await page.keyboard.press('Tab');
  await expect(page.getByRole('link', { name: '跳至工作区' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.locator('main')).toBeFocused();
  await expect(page.getByRole('navigation', { name: '工作区导航' })
    .getByRole('button', { name: '执行工作台' })).toHaveAttribute('aria-pressed', 'true');
  await page.locator('#tab-runs').click();
  await page.getByLabel('历史 Episode ID', { exact: true }).fill(original.episode.episode_id);
  await page.getByLabel('历史 Episode ID', { exact: true }).press('Enter');
  await expect(page.getByText('评测通过 (SUCCESS)', { exact: true })).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`episode_id=${original.episode.episode_id}`));
  await page.locator('#tab-experiment').click();
  await expect(page.locator('#tab-experiment')).toHaveAttribute('aria-pressed', 'true');
  await page.locator('.comparison-strategies > summary').press('Enter');
  await page.getByLabel('历史 Experiment ID', { exact: true }).fill(experiment.experiment_id);
  await page.getByLabel('历史 Experiment ID', { exact: true }).press('Enter');
  await expect(page).toHaveURL(new RegExp(`experiment_id=${experiment.experiment_id}`));
  await expect(page.locator('#exp-metrics-panel')).toContainText('1 组任务对比');
  await page.locator('#tab-runs').click();
  await page.getByLabel('历史 Episode ID', { exact: true }).fill('00000000-0000-4000-8000-000000000000');
  await page.getByLabel('历史 Episode ID', { exact: true }).press('Enter');
  await expect(page.getByRole('alert')).toContainText('错误');
  await expect(page.locator('#eval-badge')).toHaveCount(0);
  expect(mutations).toEqual([]);
  const savedValue: unknown = await (await request.get(`/api/v1/episodes/${original.episode.episode_id}`)).json();
  expect(parseApi(episodeResponseSchema, savedValue).artifact).toEqual(original);
});

test('configure before running, retain advanced settings, and explain a disabled action', async ({ page, request }) => {
  await page.goto('/?mode=single');
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  await page.getByLabel('搜索任务', { exact: true }).fill('order-status-007');
  await page.getByRole('button', { name: /order-status-007/ }).click();
  await page.getByRole('button', { name: '修改任务与配置', exact: true }).click();
  await page.getByRole('radio', { name: 'LangGraph 独立图节点调度' }).check();
  await expect(page.locator('#config-panel #run-button')).toHaveCount(0);
  await expect(page.locator('.execution-stage #run-button')).toBeVisible();
  await expect(page.locator('.single-launch-summary')).toContainText('order-status-007');
  await expect(page.locator('.single-launch-summary')).toContainText('LangGraph');
  await page.locator('#run-button').click();
  await expect(page.getByText('评测通过 (SUCCESS)', { exact: true })).toBeVisible();
  const id = new URL(page.url()).searchParams.get('episode_id');
  const savedValue: unknown = await (await request.get(`/api/v1/episodes/${id}`)).json();
  const saved = parseApi(episodeResponseSchema, savedValue).artifact;
  expect(saved.task.name).toBe('order-status-007');
  expect(saved.agent.runtime_backend).toBe('langgraph');
  await page.locator('#tab-experiment').click();
  await page.locator('.comparison-strategies > summary').click();
  await page.getByRole('button', { name: '新建对照实验', exact: true }).click();
  const settings = page.locator('.experiment-settings');
  await settings.locator('summary').press('Enter');
  await page.getByLabel('随机种子集合 (Seeds)', { exact: true }).fill('1, 1');
  await settings.locator('summary').press('Enter');
  await expect(page.locator('#run-exp-button')).toBeDisabled();
  await expect(page.getByRole('status').filter({ hasText: '请展开种子与预算设置' })).toBeVisible();
  await settings.locator('summary').press('Enter');
  await page.getByLabel('随机种子集合 (Seeds)', { exact: true }).fill('1, 7');
  await page.getByLabel('每个 Seed 重复次数', { exact: true }).fill('2');
  await settings.locator('summary').press('Enter');
  await expect(settings.locator('summary')).toContainText('Seed 1, 7 · 重复 2 次');
  await expect(page.locator('#run-exp-button')).toBeEnabled();
  await settings.locator('summary').press('Enter');
  await expect(page.getByLabel('随机种子集合 (Seeds)', { exact: true })).toHaveValue('1, 7');
  await expect(page.getByLabel('每个 Seed 重复次数', { exact: true })).toHaveValue('2');
});

test('saved results foreground provenance and replay, retaining detailed facts at four viewports', async ({ page, request }, testInfo) => {
  const response = await request.post('/api/v1/episodes', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'success', task_id: 'order-status-007',
  } });
  expect(response.ok()).toBeTruthy();
  const value: unknown = await response.json();
  const original = parseApi(episodeResponseSchema, value).artifact;
  const mutations: string[] = [];
  page.on('request', (r) => { if (r.url().includes('/api/') && r.method() !== 'GET') mutations.push(r.url()); });
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto(`/?episode_id=${original.episode.episode_id}`);
  await expect(page.getByText('评测通过 (SUCCESS)', { exact: true })).toBeVisible();
  await expect(page.getByLabel('已保存运行来源')).toContainText('Fake 离线模拟');
  await expect(page.locator('#metric-model')).toHaveText(original.agent.model.model);
  await expect(page.locator('#metric-tokens')).toHaveText(String(original.episode.token_usage.prompt_tokens + original.episode.token_usage.completion_tokens));
  await page.getByRole('button', { name: '结果分析', exact: true }).click();
  await expect(page.getByLabel('结果交付摘要', { exact: true })).toContainText('approved');
  const result = await page.locator('.episode-metrics').boundingBox();
  expect(result!.height).toBeLessThan(380);
  await page.screenshot({ path: testInfo.outputPath('results-desktop.png') });
  await page.getByRole('button', { name: '结果分析', exact: true }).click();
  const details = page.locator('.episode-details');
  await expect(details).not.toHaveAttribute('open');
  await expect(details.locator('summary')).toContainText('原厂参考：未知');
  await details.locator('summary').press('Enter');
  await expect(page.locator('#metric-cost')).toHaveText(`$${original.episode.estimated_cost.amount} USD`);
  await expect(details).toContainText('非实付费用');
  await expect(details).toContainText(original.run_config.runtime_version!);
  await details.locator('summary').press('Enter');
  const savedUrl = new URL(page.url());
  savedUrl.searchParams.delete('section');
  await page.getByRole('link', { name: '查看调用过程', exact: true }).click();
  await expect(page.locator('#trace-panel')).toBeFocused();
  await expect(page).toHaveURL(savedUrl.toString());
  await page.screenshot({ path: testInfo.outputPath('replay-desktop.png') });
  for (const width of [390, 768, 1280, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(page.getByLabel('最初输入')).toContainText('搜索订单政策文档');
    await expect(page.getByLabel('最终输出')).toContainText('approved');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    if (width === 390) {
      // The focused Trace can consume Home; explicitly reset the capture scroll position.
      await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }));
      await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
      await page.screenshot({ path: testInfo.outputPath('results-mobile.png'), fullPage: true });
    }
  }
  expect(mutations).toEqual([]);
  const savedValue: unknown = await (await request.get(`/api/v1/episodes/${original.episode.episode_id}`)).json();
  expect(parseApi(episodeResponseSchema, savedValue).artifact).toEqual(original);
});

test('unknown cost never reads as zero and failure stays visible outside details', async ({ page, request }) => {
  const response = await request.post('/api/v1/episodes', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'invalid-arguments', task_id: 'order-status-001',
  } });
  expect(response.ok()).toBeTruthy();
  const value: unknown = await response.json();
  const original = parseApi(episodeResponseSchema, value).artifact;
  // A response fixture exercises the unknown-cost display; it does not rewrite saved data.
  const fixture = structuredClone(original);
  fixture.episode.estimated_cost = { ...fixture.episode.estimated_cost, amount: '0', is_known: false };
  await page.route(`**/api/v1/episodes/${original.episode.episode_id}`, async (route) => {
    await route.fulfill({ json: { schema_version: '1.0', request_id: '00000000-0000-4000-8000-000000000001', artifact: fixture } });
  });
  await page.goto(`/?episode_id=${original.episode.episode_id}`);
  await expect(page.getByText('评测未通过 (FAILED)', { exact: true })).toBeVisible();
  await expect(page.locator('#metric-status')).toHaveText(original.episode.termination_reason);
  await expect(page.locator('.episode-metrics')).toContainText('INVALID_ARGUMENTS');
  await page.getByRole('button', { name: '结果分析', exact: true }).click();
  const details = page.locator('.episode-details');
  await expect(details).not.toHaveAttribute('open');
  await expect(details.locator('summary')).toContainText('模拟费用：未知 (未验证)');
  await expect(details.locator('summary')).not.toContainText('$0');
  await details.locator('summary').press('Enter');
  await expect(page.locator('#metric-cost')).toHaveText('未知 (未验证)');
  const savedValue: unknown = await (await request.get(`/api/v1/episodes/${original.episode.episode_id}`)).json();
  expect(parseApi(episodeResponseSchema, savedValue).artifact).toEqual(original);
});

test('an interrupted stream keeps received events visible without inventing a result', async ({ page, request }, testInfo) => {
  const response = await request.post('/api/v1/episodes', { data: {
    provider: 'fake', model: 'fake-model', scenario: 'success', task_id: 'order-status-007',
  } });
  expect(response.ok()).toBeTruthy();
  const value: unknown = await response.json();
  const original = parseApi(episodeResponseSchema, value).artifact;
  const writes: string[] = [];
  page.on('request', r => {
    if (r.method() === 'POST') writes.push(new URL(r.url()).pathname);
  });
  for (const partial of [false, true]) {
    writes.length = 0;
    // Use real saved events as a truncated SSE response fixture, with no completion.
    await page.route('**/api/v1/episodes/stream', async (route) => {
      await route.fulfill({ contentType: 'text/event-stream', body: partial
        ? original.events.slice(0, 6).map((event) => `event: trace\ndata: ${JSON.stringify(event)}\n\n`).join('') : '',
      });
    });
    await page.goto('/?mode=single');
    await page.locator('#run-button').click();
    await expect(page.getByRole('alert')).toContainText('实时连接中断');
    await expect(page.locator('#trace-panel')).toBeVisible();
    await expect(page.locator('#trace-panel')).toContainText('后端运行状态未知');
    await expect(page.locator('#eval-badge')).toHaveCount(0);
    expect(new URL(page.url()).searchParams.has('episode_id')).toBe(false);
    if (partial) {
      await expect(page.locator('#trace-panel')).toContainText(original.episode.episode_id);
      await expect(page.getByRole('region', { name: '实时工具调用流程' })).toBeVisible();
      await expect(page.getByLabel('最终输出')).toContainText('请稍后按 Episode ID 回读最终产物');
      await page.locator('#trace-panel').scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath('interrupted-stream.png') });
      const check = page.getByRole('button', { name: '查询本次结果' });
      const saved = '/api/v1/episodes/' + original.episode.episode_id;
      await page.route('**' + saved, route => route.fulfill({ status: 404, body: '' }));
      await check.click();
      await expect(page.getByRole('alert')).toContainText('暂未查到');
      await expect(page.getByRole('region', { name: '实时工具调用流程' })).toBeVisible();
      await page.unroute('**' + saved);
      await page.route('**' + saved, route => route.fulfill({ json: {
        ...(value as object), artifact: { ...original, events: original.events.slice(1) },
      } }), { times: 1 });
      await check.click();
      await expect(page.getByRole('alert')).toContainText('与已收到的事件不一致');
      await expect(page.locator('#eval-badge')).toHaveCount(0);
      await page.reload();
      await expect(page).toHaveURL(new RegExp('/runs/' + original.episode.episode_id));
      await expect(page.locator('#eval-badge')).toBeVisible();
      await expect(check).toHaveCount(0);
    } else {
      await expect(page.getByRole('region', { name: '实时工具调用流程' })).toHaveCount(0);
      await page.reload();
      await expect(page.getByText(/未收到运行 ID，无法自动查询/)).toBeVisible();
      await expect(page.getByRole('button', { name: '查询本次结果' })).toHaveCount(0);
    }
    expect(writes).toEqual(['/api/v1/episodes/stream']);
    await page.unroute('**/api/v1/episodes/stream');
  }
});

test('GridWorld resolves a missing completion on back navigation without resubmission', async ({ page }) => {
  const writes: string[] = [];
  const progress: string[] = [];
  page.on('request', r => {
    const path = new URL(r.url()).pathname;
    if (r.method() !== 'GET' && path.startsWith('/api/')) writes.push(path);
    if (path.endsWith('/execution')) progress.push(path);
  });
  await page.route('**/api/v1/episodes/stream', async route => {
    expect(route.request().postDataJSON().provider).toBe('fake');
    const response = await route.fetch();
    const body = await response.text();
    const end = body.indexOf('event: complete');
    expect(end).toBeGreaterThan(0);
    await route.fulfill({ contentType: 'text/event-stream', body: body.slice(0, end) });
  });
  await page.goto('/gridworld');
  await page.locator('#run-button').click();
  const check = page.getByRole('button', { name: '查询本次结果' });
  await expect(check).toBeVisible();
  const id = (await page.locator('.persistence-value').first().innerText()).trim();
  expect(id).toMatch(/^[0-9a-f-]{36}$/);
  const path = '**/api/v1/episodes/' + id;
  await page.route(path, route => route.fulfill({ status: 404, body: '' }));
  await page.reload();
  await expect(page.getByRole('alert')).toContainText('暂未查到');
  await expect(check).toBeVisible();
  await expect(page.getByRole('button', { name: '继续本次运行' })).toHaveCount(0);
  await page.unroute(path);
  await page.goBack();
  await expect(check).toHaveCount(0);
  await page.goForward();
  await expect(page).toHaveURL(new RegExp('/gridworld/' + id));
  await expect(page.locator('#eval-badge')).toContainText('SUCCESS');
  expect(writes).toEqual(['/api/v1/episodes/stream']);
  expect(progress).toEqual([]);
});
