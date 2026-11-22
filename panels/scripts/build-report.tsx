import { createHash } from 'node:crypto'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import { ReportTemplate } from '../src/report'

const read = (path: string) => readFileSync(path, 'utf8')
const license = read('../reports/cook-report.css').split('*/')[0] + '*/'
const css = [license, read('src/tokens.css'), read('src/report.css')].join('\n')
const html = '<!doctype html>\n' + renderToStaticMarkup(<ReportTemplate css={css} />) + '\n'
const output = '../reports/panel'
const file = 'report.template.html'
mkdirSync(output, { recursive: true })
writeFileSync(output + '/' + file, html)
const manifest = { version: 1, files: { [file]: createHash('sha256').update(html).digest('hex') } }
writeFileSync(output + '/manifest.json', JSON.stringify(manifest, null, 2) + '\n')
