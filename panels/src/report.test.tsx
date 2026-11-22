import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import { ReportTemplate } from './report'
import { Badge } from './primitives'

test('the distributed document is the shared component tree with the current semantic CSS', () => {
  const read = (file: string) => readFileSync(file, 'utf8')
  const license = read('../reports/cook-report.css').split('*/')[0] + '*/'
  const css = [license, read('src/tokens.css'), read('src/report.css')].join('\n')
  const markup = renderToStaticMarkup(<ReportTemplate css={css} />)
  assert.equal(read('../reports/panel/report.template.html'), '<!doctype html>\n' + markup + '\n')
  assert.equal(read('dist/report.template.html'), read('../reports/panel/report.template.html'))
  assert.deepEqual(Array.from(markup.matchAll(/{{(\w+)}}/g), match => match[1]).sort(),
    ['context', 'date', 'outcome', 'report_id', 'report_id', 'review_link', 'run_id', 'task_id', 'title', 'title', 'validation'])
  assert.doesNotMatch(markup, /<script|<link|<img|@import|url\(/i)
})

test('neutral task badge and labelled status badge share the badge slot', () => {
  assert.match(renderToStaticMarkup(<Badge>Task #42</Badge>), /data-slot="badge" data-variant="secondary">Task #42/)
  assert.match(renderToStaticMarkup(<Badge status="done" />), /data-status="done".*Done/)
})
