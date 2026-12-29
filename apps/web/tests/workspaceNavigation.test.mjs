import assert from 'node:assert/strict';
import test from 'node:test';
import { areaFor, canonicalLocation, routeParams, sectionFor, workspaceFor } from '../src/workspaceNavigation.ts';

const base = 'http://127.0.0.1:5173';

test('Windpost is a standalone GridWorld scene and ignores stale run links', () => {
  const url = new URL('/gridworld/windpost/?episode_id=stale&harbor_run=stale&experiment_job_id=stale', base);
  assert.equal(workspaceFor(url), 'windpost');
  assert.equal(areaFor(workspaceFor(url)), 'gridworld');
  assert.equal(routeParams(url).size, 0);
  assert.equal(canonicalLocation(url).href, base + '/gridworld/windpost');
});
const episode = '10000000-0000-4000-8000-000000000001';
const experiment = '10000000-0000-4000-8000-000000000002';

test('legacy bookmarks and new page URLs resolve to the same saved identity and workspace', () => {
  for (const [old, next, workspace, key, id] of [
    [`/?episode_id=${episode}`, `/runs/${episode}`, 'episode', 'episode_id', episode],
    [`/?experiment_id=${experiment}`, `/experiments/${experiment}`, 'experiment', 'experiment_id', experiment],
    [`/?experiment_job_id=${experiment}`, `/experiments/jobs/${experiment}`, 'experiment', 'experiment_job_id', experiment],
  ]) {
    assert.equal(workspaceFor(new URL(old, base)), workspace);
    assert.equal(workspaceFor(new URL(next, base)), workspace);
    assert.equal(routeParams(new URL(next, base)).get(key), id);
    const canonical = canonicalLocation(new URL(old, base));
    assert.equal(canonical.pathname, next);
    assert.equal(canonical.searchParams.get(key), id);
    assert.equal(canonicalLocation(canonical).href, canonical.href);
  }
});

test('page navigation cannot inherit a different area or silently restore a run', () => {
  for (const [path, expected] of [['/tasks', 'tasks'], ['/runs', 'runs'], ['/workbench', 'workbench'],
    ['/experiments', 'experiments'], ['/experiments/new', 'experiment-new']]) {
    const url = new URL(path, base);
    assert.equal(workspaceFor(url), expected);
    assert.equal(routeParams(url).get('episode_id'), null);
    assert.equal(routeParams(url).get('experiment_id'), null);
  }
  const navigating = new URL(`/tasks?page=tasks&episode_id=${episode}`, base);
  const canonical = canonicalLocation(navigating);
  assert.equal(canonical.pathname, `/runs/${episode}`);
  assert.equal(canonical.searchParams.has('page'), false);
  assert.equal(workspaceFor(canonical), 'episode');
  assert.equal(workspaceFor(new URL('/?mode=single', base)), 'workbench');
  assert.equal(areaFor('experiment-new'), 'experiments');
  assert.equal(areaFor('episode'), 'runs');
  assert.equal(workspaceFor(new URL('/', base)), 'tasks');
  assert.equal(canonicalLocation(new URL('/', base)).pathname, '/tasks');
  assert.equal(workspaceFor(new URL('/?mode=experiment', base)), 'experiment-new');
  assert.equal(canonicalLocation(new URL(`/runs/${episode}?mode=single`, base)).pathname, '/workbench');
});

test('detail sections deep-link without changing the saved identity', () => {
  for (const section of ['results', 'review', 'unknown']) {
    const url = new URL(`/?episode_id=${episode}&section=${section}`, base);
    assert.equal(sectionFor(url), section === 'unknown' ? 'process' : section);
    assert.equal(canonicalLocation(url).searchParams.get('episode_id'), episode);
    const direct = new URL(`/runs/${episode}?section=${section}`, base);
    assert.equal(canonicalLocation(direct).pathname, `/runs/${episode}`);
  }
});

test('GridWorld has an independent workspace and read-only history URLs', () => {
  const home = new URL('/gridworld?mode=single', base);
  assert.equal(workspaceFor(home), 'gridworld');
  assert.equal(canonicalLocation(home).href, new URL('/gridworld', base).href);
  const direct = new URL(`/gridworld/${episode}?section=results`, base);
  assert.equal(workspaceFor(direct), 'gridworld-episode');
  assert.equal(areaFor(workspaceFor(direct)), 'gridworld');
  assert.equal(routeParams(direct).get('episode_id'), episode);
  assert.equal(canonicalLocation(direct).pathname, direct.pathname);
  assert.equal(sectionFor(canonicalLocation(direct)), 'results');
});

test('cooperative links stay within GridWorld and retain only their own saved comparison', () => {
  for (const path of ['/cooperative', '/cooperative/', '/gridworld/cooperative']) {
    const old = new URL(path + '?comparison_id=' + episode + '&episode_id=stale', base);
    const url = canonicalLocation(old);
    assert.equal(url.pathname, '/gridworld/cooperative');
    assert.equal(workspaceFor(url), 'cooperative');
    assert.equal(areaFor(workspaceFor(url)), 'gridworld');
    assert.equal(url.searchParams.get('comparison_id'), episode);
    assert.equal(routeParams(url).get('episode_id'), null);
  }
});

test('Fog Harbor remains a separate read-only view inside GridWorld', () => {
  const direct = new URL('/gridworld/harbor/?episode_id=stale&comparison_id=stale', base);
  assert.equal(workspaceFor(direct), 'harbor');
  assert.equal(areaFor(workspaceFor(direct)), 'gridworld');
  assert.equal(routeParams(direct).size, 0);
  assert.equal(canonicalLocation(direct).href, new URL('/gridworld/harbor', base).href);
  const saved = new URL('/gridworld/harbor/?harbor_run=' + episode + '&episode_id=stale', base);
  assert.equal(canonicalLocation(saved).href, new URL('/gridworld/harbor?harbor_run=' + episode, base).href);
  assert.equal(routeParams(saved).get('episode_id'), null);
  assert.equal(workspaceFor(saved), 'harbor');
});
