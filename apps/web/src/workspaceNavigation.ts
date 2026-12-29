export type Workspace = 'tasks' | 'workbench' | 'gridworld' | 'gridworld-episode' | 'cooperative' | 'harbor' | 'windpost' | 'runs' | 'episode' | 'experiments' | 'experiment-new' | 'experiment';
export type WorkspaceArea = 'tasks' | 'workbench' | 'gridworld' | 'runs' | 'experiments';
export type EpisodeSection = 'process' | 'results' | 'review';

export const cooperativePath = '/gridworld/cooperative';
export const harborPath = '/gridworld/harbor';
export const windpostPath = '/gridworld/windpost';
const windpostRoute = /^\/gridworld\/windpost\/?$/;
const harborRoute = /^\/gridworld\/harbor\/?$/;
const cooperativeRoute = /^\/(?:gridworld\/)?cooperative\/?$/;

/** Read old query links and new page URLs without executing or restoring anything. */
export function routeParams(url: URL): URLSearchParams {
  if (windpostRoute.test(url.pathname)) return new URLSearchParams();
  if (harborRoute.test(url.pathname)) {
    const run = url.searchParams.get('harbor_run');
    return new URLSearchParams(run && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(run)
      ? { harbor_run: run.toLowerCase() } : undefined);
  }
  const params = new URLSearchParams(url.search);
  if (cooperativeRoute.test(url.pathname)) {
    const id = params.get('comparison_id');
    return new URLSearchParams(id ? { comparison_id: id } : undefined);
  }
  const gridworld = /^\/gridworld(?:\/([^/]+))?\/?$/.exec(url.pathname);
  if (gridworld) {
    if (gridworld[1] && !params.has('episode_id')) {
      try { params.set('episode_id', decodeURIComponent(gridworld[1])); }
      catch { params.set('episode_id', gridworld[1]); }
    }
    params.delete('page');
    params.delete('mode');
    params.delete('experiment_id');
    params.delete('experiment_job_id');
    return params;
  }
  if (!params.has('episode_id') && !params.has('experiment_id') && !params.has('experiment_job_id')) {
    const parts = url.pathname.split('/').filter(Boolean);
    if (parts[0] === 'runs' && parts.length === 2) params.set('episode_id', parts[1]);
    else if (parts[0] === 'experiments' && parts[1] === 'jobs' && parts.length === 3) params.set('experiment_job_id', parts[2]);
    else if (parts[0] === 'experiments' && parts.length === 2 && parts[1] !== 'new') params.set('experiment_id', parts[1]);
  }
  if (url.pathname === '/tasks') params.set('page', 'tasks');
  if (url.pathname === '/runs') params.set('page', 'runs');
  if (url.pathname === '/workbench') params.set('mode', 'single');
  if (url.pathname === '/experiments') params.set('page', 'experiments');
  return params;
}

export function workspaceFor(url: URL): Workspace {
  if (windpostRoute.test(url.pathname)) return 'windpost';
  if (harborRoute.test(url.pathname)) return 'harbor';
  if (cooperativeRoute.test(url.pathname)) return 'cooperative';
  const params = routeParams(url);
  if (url.pathname === '/gridworld' || url.pathname.startsWith('/gridworld/')) {
    return params.get('episode_id') ? 'gridworld-episode' : 'gridworld';
  }
  if (params.get('experiment_job_id') || params.get('experiment_id')) return 'experiment';
  if (params.get('episode_id')) return 'episode';
  const page = params.get('page');
  if (page === 'tasks' || page === 'runs' || page === 'experiments') return page;
  if (url.pathname === '/' && !params.has('mode')) return 'tasks';
  return params.get('mode') === 'single' ? 'workbench' : 'experiment-new';
}

export function areaFor(workspace: Workspace): WorkspaceArea {
  if (workspace === 'episode') return 'runs';
  if (workspace === 'gridworld-episode' || workspace === 'cooperative' || workspace === 'harbor' || workspace === 'windpost') return 'gridworld';
  if (workspace === 'experiment-new' || workspace === 'experiment') return 'experiments';
  return workspace;
}

export function sectionFor(url: URL): EpisodeSection {
  const section = url.searchParams.get('section');
  return section === 'results' || section === 'review' ? section : 'process';
}

/** Keep query IDs for old bookmarks and integrations while giving pages stable paths. */
export function canonicalLocation(input: URL): URL {
  const url = new URL(input);
  const params = url.searchParams;
  const workspace = workspaceFor(url);
  if (workspace === 'harbor' || workspace === 'windpost') {
    url.pathname = workspace === 'windpost' ? windpostPath : harborPath;
    url.search = routeParams(input).toString();
    return url;
  }
  if (workspace === 'cooperative') {
    url.pathname = cooperativePath;
    url.search = routeParams(input).toString();
    return url;
  }
  if (areaFor(workspace) === 'gridworld') {
    url.search = routeParams(url).toString();
    const id = url.searchParams.get('episode_id');
    url.pathname = id ? `/gridworld/${encodeURIComponent(id)}` : '/gridworld';
    return url;
  }
  if (!params.has('mode') && !params.has('page') && !params.has('episode_id')
    && !params.has('experiment_id') && !params.has('experiment_job_id')) {
    const saved = routeParams(url);
    for (const key of ['episode_id', 'experiment_id', 'experiment_job_id']) {
      const id = saved.get(key);
      if (id) params.set(key, id);
    }
  }
  if (params.get('experiment_job_id')) url.pathname = `/experiments/jobs/${encodeURIComponent(params.get('experiment_job_id')!)}`;
  else if (params.get('experiment_id')) url.pathname = `/experiments/${encodeURIComponent(params.get('experiment_id')!)}`;
  else if (params.get('episode_id')) url.pathname = `/runs/${encodeURIComponent(params.get('episode_id')!)}`;
  else if (params.get('page') === 'tasks') url.pathname = '/tasks';
  else if (params.get('page') === 'runs') url.pathname = '/runs';
  else if (params.get('page') === 'experiments') url.pathname = '/experiments';
  else if (url.pathname === '/' && !params.has('mode') && !params.has('page')) url.pathname = '/tasks';
  else url.pathname = params.get('mode') === 'single' ? '/workbench' : '/experiments/new';
  if (params.has('episode_id') || params.has('experiment_id') || params.has('experiment_job_id')) params.delete('page');
  return url;
}
