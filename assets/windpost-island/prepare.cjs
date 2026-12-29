// Run with Node after installing apps/web's locked dependencies.
const path = require('node:path')
const fs = require('node:fs')
const root = path.resolve(__dirname, '../..')
const modules = path.join(root, 'apps/web/node_modules')
const out = path.join(root, 'artifacts/windpost-island')
const source = name => fs.readFileSync(path.join(__dirname, name), 'utf8')
const viewer = path.join(root, 'apps/web/windpost')
const model = fs.readFileSync(path.join(viewer, '04_Polar_Relay.glb'))
const json = JSON.parse(model.subarray(20, 20 + model.readUInt32LE(12)).toString('utf8'))
const manifest = JSON.parse(source('Slots.json')).scenes[0]
if (json.animations.length !== 1 || manifest.slots.length !== 9) throw Error('Missing animation or stations')
for (const { slot, grip, placeholder } of manifest.slots) {
  const node = json.nodes.find(n => n.name === slot.name)
  const children = node.children.map(i => json.nodes[i].name)
  if (grip.length !== 2 || ![placeholder, ...grip.map(g => g.name)].every(n => children.includes(n))) {
    throw Error('Station mismatch: ' + slot.name)
  }
}
const script = require(path.join(modules, 'esbuild')).buildSync({
  entryPoints: [path.join(viewer, 'island.js')],
  loader: { '.glb': 'binary' },
  minify: true, write: false, bundle: true, nodePaths: [modules], legalComments: 'inline'
}).outputFiles[0].text
const html = fs.readFileSync(path.join(viewer, 'index.html'), 'utf8')
  .replace('<script type="module" src="./island.js"></script>', () => '<script>' + script + '</script>')
const license = fs.readFileSync(path.join(modules, 'three/LICENSE'), 'utf8')
fs.mkdirSync(out, { recursive: true })
for (const file of ['Compare.html', '04_Polar_Relay.png', 'Before.png']) {
  fs.copyFileSync(path.join(__dirname, file), path.join(out, file))
}
fs.writeFileSync(path.join(out, 'Island.html'), html + '\n<!--\n' + license + '\n-->\n')
console.log('Windpost Island ready:', out)
