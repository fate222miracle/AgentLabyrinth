// Run explicitly against a local PostgreSQL dispatch lab with the model gate enabled.
import assert from 'node:assert/strict';
import { chromium } from '@playwright/test';

const port = Number(process.argv[2]);
assert(Number.isInteger(port) && port > 0 && port < 65536);
const baseURL = 'http://127.0.0.1:' + port;
const browser = await chromium.launch({ channel: process.env.AGENTLABYRINTH_E2E_CHANNEL ?? 'msedge' });
try {
  const context = await browser.newContext({ baseURL });
  context.setDefaultTimeout(12000);
  const meta = await context.request.get('/api/v1/meta');
  assert.equal(meta.headers()['x-tutorial-reconnect'], '1');
  const posts = [];
  const reconnects = [];
  context.on('request', req => {
    if (req.method() === 'POST') posts.push(req.postDataJSON());
    if (req.url().includes('/gridworld/requests/')) reconnects.push(new URL(req.url()));
  });
  for (const phase of ['before-id', 'close', 'abort', 'saved']) {
    const discard = phase === 'before-id' || phase === 'saved';
    let page = await context.newPage();
    await page.goto('/gridworld');
    if (discard) await page.evaluate(phase => {
      // Let the server accept the request, but never hand a frame to the application.
      const original = window.fetch;
      window.fetch = async (url, init) => {
        const response = await original(url, init);
        if (url !== '/api/v1/episodes/stream') return response;
        if (phase === 'saved') await response.text();
        else await response.body.cancel();
        window.dropped = true;
        throw new TypeError('Injected stream interruption');
      };
    }, phase);
    if (phase === 'abort') await page.evaluate(() => {
      const original = window.fetch;
      const controller = new AbortController();
      window.disconnect = () => controller.abort();
      window.fetch = (url, init) => original(url, url === '/api/v1/episodes/stream'
        ? { ...init, signal: controller.signal } : init);
    });
    const count = posts.length;
    await page.locator('#run-button').click();
    if (discard) await page.waitForFunction(() => window.dropped);
    else await page.waitForFunction(() => /^[0-9a-f-]{36}$/.test(
      document.querySelector('.persistence-value')?.textContent?.trim() ?? ''));
    const knownId = discard ? null : (await page.locator('.persistence-value').first().innerText()).trim();
    const request = posts[count].request_id;
    assert.equal(posts[count].provider, 'fake');
    assert.equal(posts[count].task_id, 'key-door-001-v1');
    assert.equal(await page.evaluate(() => localStorage.getItem('al_pending_tutorial')), request);
    if (phase !== 'abort') {
      await page.close();
      page = await context.newPage();
      await page.goto('/gridworld');
    } else await page.evaluate(() => window.disconnect());
    await page.getByRole('button', { name: '重新连接本局' }).click();
    await page.waitForURL(url => url.searchParams.has('episode_id'));
    const episode = new URL(page.url()).searchParams.get('episode_id');
    assert.match(episode, /^[0-9a-f-]{36}$/);
    if (knownId) assert.equal(episode, knownId);
    assert.equal(reconnects.at(-1).pathname, '/api/v1/gridworld/requests/' + request + '/stream');
    const after = Number(reconnects.at(-1).searchParams.get('after'));
    assert(phase === 'abort' ? after > 0 : after === 0);
    const { artifact } = await (await context.request.get('/api/v1/episodes/' + episode)).json();
    assert.equal(artifact.evaluation.success, true);
    assert.equal(artifact.episode.model_call_count, 8);
    assert.equal(artifact.episode.tool_call_count, 8);
    assert.equal(new Set(artifact.events.map(e => e.event_id)).size, artifact.events.length);
    const url = reconnects.at(-1);
    const replay = await (await context.request.get(url.href)).text();
    const data = replay.split('\n').filter(s => s.startsWith('data: ')).map(s => JSON.parse(s.slice(6)));
    const completed = data.pop();
    assert.equal(completed.request_id, request);
    assert.equal(artifact.episode.episode_id, episode);
    assert.deepEqual(completed.artifact, artifact);
    assert.deepEqual(data, artifact.events.slice(after));
    assert.equal(await page.evaluate(() => localStorage.getItem('al_pending_tutorial')), null);
    await page.getByRole('button', { name: '查看保存详情与回放' }).click();
    const slider = page.getByRole('slider', { name: '动画进度', exact: true });
    await slider.fill(await slider.getAttribute('max'));
    await page.reload();
    await page.locator('#btn-copy-id').waitFor();
    assert.equal(posts.length, count + 1);
    console.log({ phase, episode, after, events: artifact.events.length, posts: posts.length - count });
    await page.close();
  }
} finally {
  await browser.close();
}
