import { createReadStream } from 'node:fs';
import { readFile, readdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

const apiPort = Number(
  process.env.AGENTLABYRINTH_E2E_PROXY_API_PORT ??
    process.env.AGENTLABYRINTH_E2E_API_PORT ??
    '8000',
);
if (!Number.isInteger(apiPort) || apiPort < 1 || apiPort > 65535) {
  throw new Error('The E2E API proxy port must be an integer between 1 and 65535');
}

const harborFiles = new Map([
  ['three-days.html', 'text/html; charset=utf-8'],
  ['three-days-example.html', 'text/html; charset=utf-8'],
  ['harbor3d/viewer.js', 'text/javascript; charset=utf-8'],
  ...['fog-harbor.glb', 'iuno-chibi.glb', 'lindewein.glb', 'elda.glb']
    .map(name => ['harbor3d/' + name, 'model/gltf-binary'] as const),
]);

const harborRunFile = /^run-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.(html|json)$/;

async function harborRunIndex(directory: string): Promise<unknown[]> {
  const names = new Set(await readdir(directory));
  const entries = [...names].filter(name => name.endsWith('.json') && harborRunFile.test(name)
    && names.has(name.slice(0, -5) + '.html'));
  const summaries = await Promise.allSettled(entries.map(async name => {
    const data: unknown = JSON.parse(await readFile(resolve(directory, name), 'utf-8'));
    if (!data || typeof data !== 'object' || !('id' in data)
      || data.id !== harborRunFile.exec(name)?.[1]) throw new Error('Unexpected voyage identity');
    return data;
  }));
  return summaries.flatMap(result => result.status === 'fulfilled' ? [result.value] : []);
}

function localHarbor(directory: string): Plugin {
  return {
    name: 'local-harbor-replay',
    configureServer(server) {
      server.middlewares.use('/_local/fog-harbor', (req, res) => {
        const path = (req.url ?? '').split('?')[0].slice(1);
        const isIndex = path === 'saved-runs.json';
        const isLive = path === 'live.html';
        const mime = harborFiles.get(path) ?? (harborRunFile.test(path) && path.endsWith('.html')
          ? 'text/html; charset=utf-8' : undefined);
        const loopback = ['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket.remoteAddress ?? '');
        if ((!mime && !isIndex && !isLive) || !loopback || !['GET', 'HEAD'].includes(req.method ?? '')) {
          res.statusCode = 404;
          res.end();
          return;
        }
        res.setHeader('X-Content-Type-Options', 'nosniff');
        res.setHeader('Cache-Control', 'no-store');
        if (isLive) {
          const templatePath = resolve(server.config.root, '../../docs/design/fog-harbor.html');
          void readFile(templatePath, 'utf-8').then(template => {
            const data = JSON.stringify({ source: '运行现场 · 已确认班次', model: '',
              live: true, harbor3d: true, shifts: [], frames: [] });
            const html = template.replace('<!--REPLAY-->', data);
            res.setHeader('Content-Type', 'text/html; charset=utf-8');
            res.end(req.method === 'HEAD' ? undefined : html);
          }).catch(() => { res.statusCode = 503; res.end(); });
          return;
        }
        if (isIndex) {
          void harborRunIndex(directory).then(items => {
            res.setHeader('Content-Type', 'application/json; charset=utf-8');
            res.end(req.method === 'HEAD' ? undefined : JSON.stringify(items));
          }).catch(() => { res.statusCode = 503; res.end(); });
          return;
        }
        const stream = createReadStream(resolve(directory, path));
        stream.once('open', () => {
          res.setHeader('Content-Type', mime!);
          if (req.method === 'HEAD') {
            stream.destroy();
            res.end();
          } else stream.pipe(res);
        });
        stream.once('error', () => {
          if (res.headersSent) res.destroy();
          else { res.statusCode = 404; res.end(); }
        });
        res.once('close', () => stream.destroy());
      });
    },
  };
}

export default defineConfig(({ command }) => {
  const directory = command === 'serve' ? process.env.AGENTLABYRINTH_HARBOR_REPLAYS : undefined;
  return {
    define: { __FOG_HARBOR_ENABLED__: JSON.stringify(Boolean(directory)) },
    plugins: directory ? [react(), localHarbor(directory)] : [react()],
    build: {
      rollupOptions: { input: ['index.html', 'windpost/index.html'] },
    },
    server: {
    host: directory ? '127.0.0.1' : '0.0.0.0',
    port: 5173,
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${apiPort}`,
        changeOrigin: true,
      },
    },
    },
  };
});
