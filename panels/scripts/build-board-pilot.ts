import { build } from 'vite'
import tailwindcss from '@tailwindcss/vite'
import { copyFileSync, readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { createHash } from 'node:crypto'

const dir = '../board/panel'
mkdirSync(dir, { recursive: true })
const built = await build({configFile: false, publicDir: false, plugins: [tailwindcss()],
  experimental: { renderBuiltUrl(name) {
    if (name.endsWith('.woff2')) return '/board-panel/InterVariable.woff2'
    throw Error('Unexpected board asset ' + name)
  } },
  build: { write: false, assetsInlineLimit: 0, rollupOptions: {input: 'src/board-entry.tsx'} }
})
const result = (Array.isArray(built) ? built[0] : built) as import('rollup').RollupOutput
const js = result.output.find(item => item.type === 'chunk' && item.isEntry)
const css = result.output.find(item => item.type === 'asset' && item.fileName.endsWith('.css'))
if (js?.type !== 'chunk' || css?.type !== 'asset' || js.imports.length || js.dynamicImports.length) throw Error('Incomplete board build')
writeFileSync(dir + '/board.js', js.code)
writeFileSync(dir + '/board.css', css.source)
const read = (path: string) => readFileSync(path, 'utf8')
writeFileSync(dir + '/LICENSES.txt', [read('../reports/cook-report.css').split('*/')[0] + '*/',
  ...['react','react-dom','scheduler','tailwindcss'].map(pkg => read('node_modules/' + pkg + '/LICENSE')),
  read('../usage/fonts/OFL.txt')].join('\n\n'))
for (const theme of ['light', 'dark']) {
  copyFileSync('src/brand/' + theme + '.png', dir + '/' + theme + '.png')
}
const paths = {'board.js': dir + '/board.js', 'board.css': dir + '/board.css',
  'InterVariable.woff2': '../usage/fonts/InterVariable.woff2', 'light.png': dir + '/light.png',
  'dark.png': dir + '/dark.png', 'refresh.js': '../board/board.js'}
const files = Object.fromEntries(Object.entries(paths).map(([name, path]) =>
  [name, createHash('sha256').update(readFileSync(path)).digest('hex')]))
writeFileSync(dir + '/manifest.json', JSON.stringify({version: 1, files}, null, 2) + '\n')
