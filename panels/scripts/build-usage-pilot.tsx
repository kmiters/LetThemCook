// Run from panels/ with the foundation lockfile installed.
import { renderToStaticMarkup } from 'react-dom/server'
import { readFileSync, mkdirSync, writeFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { build } from 'vite'
import tailwindcss from '@tailwindcss/vite'
import { UsagePilot } from '../src/usage-pilot'

const classic = readFileSync('../usage/index.html', 'utf8')
// Both views show the exact same locally authored pricing and source notes.
const notes = classic.match(/<details class="notes">[\s\S]*?<\/details>/g)
if (notes?.length !== 1) throw Error('Expected the classic pricing notes')
const result = await build({
  configFile: false, plugins: [tailwindcss()], publicDir: false,
  experimental: { renderBuiltUrl(filename) {
    if (filename.endsWith('.woff2')) return '/fonts/InterVariable.woff2'
    throw Error('Unexpected CSS dependency: ' + filename)
  } },
  build: { write: false, assetsInlineLimit: 0, rollupOptions: { input: 'src/usage-pilot.css' } },
})
const outputs = (Array.isArray(result) ? result[0] : result) as import('rollup').RollupOutput
const css = outputs.output.find(item => item.type === 'asset' && item.fileName.endsWith('.css'))
if (css?.type !== 'asset') throw Error('Missing panel stylesheet')
const notices = readFileSync('../reports/cook-report.css', 'utf8').split('*/')[0] + '*/\n' +
  '/*! Tailwind CSS\n' + readFileSync('node_modules/tailwindcss/LICENSE', 'utf8') + '*/\n'
const dir = '../usage/panel'
mkdirSync(dir, {recursive: true})
const files: Record<string, string> = {}
for (const [name, body] of Object.entries({
  'index.html': '<!doctype html>\n' + renderToStaticMarkup(<UsagePilot notes={notes[0]}/>) + '\n',
  'panel.css': notices + css.source,
})) {
  writeFileSync(dir + '/' + name, body)
  files[name] = createHash('sha256').update(body).digest('hex')
}
writeFileSync(dir + '/manifest.json', JSON.stringify({version: 1, files}, null, 2) + '\n')
