import { test, expect } from '@playwright/test';
import { parseApi, episodeResponseSchema } from '../src/apiContracts';

for (const cutoff of ['no-id', 'first-event', 'before-complete']) {
  test('interrupted stream lookup is read-only at ' + cutoff, async ({ page, request }) => {
    const saved = parseApi(episodeResponseSchema, await (await request.post('/api/v1/episodes', {
      data: { provider: 'fake', model: 'fake-model', scenario: 'success', task_id: 'order-status-007' },
    })).json());
    const id = saved.artifact.episode.episode_id;
    const events = saved.artifact.events.slice(0, cutoff === 'no-id' ? 0 : cutoff === 'first-event' ? 1 : undefined);
    const writes: string[] = [];
    page.on('request', r => { if (r.url().includes('/api/') && r.method() !== 'GET') writes.push(r.url()); });
    await page.route('**/api/v1/episodes/stream', route => route.fulfill({ contentType: 'text/event-stream',
      body: events.map(event => 'event: trace\ndata: ' + JSON.stringify(event) + '\n\n').join('') }));
    await page.goto('/workbench');
    await page.locator('#run-button').click();
    await expect(page.getByRole('alert')).toContainText('实时连接中断');
    const lookup = page.getByRole('button', { name: '只读查询本次结果' });
    if (!events.length) {
      await expect(lookup).toHaveCount(0);
      await expect(page.locator('#trace-panel')).toContainText('重复启动可能再次计费');
      await page.goto('/runs');
      await expect(page.locator('.record-row')).toHaveCount(0);
    } else {
      await expect(lookup).toBeVisible();
      if (cutoff === 'first-event') {
        await page.route('**/api/v1/episodes/' + id, route => route.fulfill({ status: 404, json: {} }), { times: 1 });
        await lookup.click();
        await expect(page.getByRole('alert')).toContainText('未重新执行');
        await expect(page.locator('#trace-panel')).toContainText(id);
        await lookup.click();
      } else {
        await page.reload();
        await expect(page.getByLabel('最终输出')).toContainText('评测结论：通过');
        await expect(page).toHaveURL(new RegExp('/runs/' + id));
        await page.goto('/runs');
        await expect(page.locator('.record-row')).toHaveCount(1);
        await page.locator('.record-row').filter({ hasText: id }).click();
      }
      await expect(page.getByLabel('最终输出')).toContainText('评测结论：通过');
      await expect(page.locator('.persistence-value').first()).toContainText(id);
    }
    expect(writes).toHaveLength(1);
    expect(writes[0]).toContain('/episodes/stream');
  });
}
