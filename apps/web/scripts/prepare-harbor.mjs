import { copyFile, readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

const web = fileURLToPath(new URL('../', import.meta.url));
const root = resolve(web, '../..');
const assets = resolve(root, 'assets/fog-harbor');
const archive = resolve(process.argv[2] || resolve(root, 'artifacts/harbor-first-day/web'));
const outDir = resolve(archive, 'harbor3d');
const template = await readFile(resolve(root, 'docs/design/fog-harbor.html'), 'utf8');
const data = JSON.parse(await readFile(resolve(assets, 'example.json'), 'utf8'));
if (!template.includes('<!--REPLAY-->') || !data.harbor3d || data.frames.length !== 9) {
  throw new Error('Invalid Fog Harbor demo');
}
await build({
  root: web, configFile: false, publicDir: false, envFile: false,
  build: {
    outDir, emptyOutDir: false,
    lib: { entry: resolve(web, 'scripts/harbor-viewer.js'), formats: ['es'], fileName: () => 'viewer.js' },
  },
});
for (const name of ['fog-harbor.glb', 'elda.glb', 'iuno-chibi.glb']) {
  await copyFile(resolve(assets, name), resolve(outDir, name));
}
await copyFile(resolve(web, 'public/gridworld/lindewein.glb'), resolve(outDir, 'lindewein.glb'));
await copyFile(resolve(web, 'node_modules/three/LICENSE'), resolve(outDir, 'three-LICENSE.txt'));
const html = template.replace('<!--REPLAY-->', () => JSON.stringify(data).replaceAll('<', '\\u003c'));
await writeFile(resolve(archive, 'three-days-example.html'), html);
