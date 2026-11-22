import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, writeFileSync } from 'node:fs'

const read = (path: string) => readFileSync(path, 'utf8')
const write = (name: string, text: string) => writeFileSync('dist/' + name, text)
const hash = (path: string) => createHash('sha256').update(readFileSync(path)).digest('hex')
const license = read('../reports/cook-report.css').split('*/')[0] + '*/'
write('report.template.html', read('../reports/panel/report.template.html'))
write('licenses.txt', [license, read('../usage/fonts/OFL.txt'), read('node_modules/react/LICENSE'),
  read('node_modules/tailwindcss/LICENSE')].join('\n\n'))
const files = ['.vite/manifest.json', 'board.html', 'usage.html', 'report.template.html', 'licenses.txt',
  ...readdirSync('dist/assets').sort().map(name => 'assets/' + name)]
write('manifest.json', JSON.stringify({ version: 1, lock: hash('package-lock.json'),
  files: Object.fromEntries(files.map(name => [name, hash('dist/' + name)])) }, null, 2) + '\n')
