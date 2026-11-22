// Build the inert report with the same Card markup and semantic styles as the UI.
import { renderToStaticMarkup } from 'react-dom/server'
import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { Card } from '../src/primitives'

const read = (path: string) => readFileSync(path, 'utf8')
const write = (name: string, text: string) => writeFileSync('dist/' + name, text)
const hash = (path: string) => createHash('sha256').update(readFileSync(path)).digest('hex')
const license = read('../reports/cook-report.css').split('*/')[0] + '*/'
const style = license + '\n' + read('src/tokens.css') + '\n' + read('src/report.css')
const report = renderToStaticMarkup(<html lang="en"><head><meta charSet="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/><meta name="referrer" content="no-referrer"/>
  <title>{'{{title}} · Cook report #{{report_id}}'}</title><style>{style}</style></head>
  <body><main className="report"><header><span data-slot="badge">{'Task #{{task_id}}'}</span>
  <p>{'{{context}} · Cook report #{{report_id}} · Run #{{run_id}}'}</p>
  <h1>{'{{title}}'}</h1><p>{'{{date}} UTC'}</p></header>
  <Card title="Outcome" id="outcome-title">{'{{outcome}}{{review_link}}'}</Card>
  <Card title="Validation" id="validation-title">{'{{validation}}'}</Card></main></body></html>)
write('report.template.html', '<!doctype html>\n' + report)
write('licenses.txt', [license, read('../usage/fonts/OFL.txt'), read('node_modules/react/LICENSE'),
  read('node_modules/tailwindcss/LICENSE')].join('\n\n'))
const files = ['.vite/manifest.json', 'board.html', 'usage.html', 'report.template.html', 'licenses.txt',
  ...readdirSync('dist/assets').sort().map(name => 'assets/' + name)]
write('manifest.json', JSON.stringify({ version: 1, lock: hash('package-lock.json'),
  files: Object.fromEntries(files.map(name => [name, hash('dist/' + name)])) }, null, 2) + '\n')
