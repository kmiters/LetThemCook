import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup as html } from 'react-dom/server'
import { Badge, Button, Card, EmptyState, ErrorState, Select, Table, Tabs } from './primitives'
import { labels, queues, scenarios, usageSummary, type Project, type Status } from './model'
import project from '../fixtures/project.json'

test('sample groups partition every registered task, including cancelled', () => {
  const groups = queues((project as Project).tasks)
  assert.deepEqual(Object.values(groups).map(group => group.length), [4, 2, 1])
  assert.equal(new Set(Object.values(groups).flat().map(t => t.id)).size, project.tasks.length)
})
test('unpriced tokens stay in the total and out of the priced subtotal', () => {
  const rows = [{model: 'A', tokens: 40, usd: 0.12}, {model: 'B', tokens: 60, usd: null}]
  assert.deepEqual(usageSummary(rows), {tokens: 100, cost: 0.12, priced: true, partial: true})
  assert.equal(usageSummary(rows.slice(1)).priced, false)
})
test('all status keys have visible labels independent of color', () => {
  for (const key of Object.keys(labels) as Status[]) assert.ok(html(<Badge status={key}/>).includes(labels[key]))
})
test('primitives expose native controls, table associations and state announcements', () => {
  const noop = () => {}
  assert.match(html(<Card title="Outcome">{'<img>'}</Card>), /&lt;img&gt;/)
  assert.match(html(<Button onClick={noop}>Retry</Button>), /type="button"/)
  assert.match(html(<Select label="State" value="ready" options={scenarios} onChange={noop}/>), /<label[^>]*>State<select>/)
  assert.match(html(<EmptyState>No tasks</EmptyState>), /role="status"/)
  assert.match(html(<ErrorState onRetry={noop}>Offline</ErrorState>), /role="alert"/)
  assert.match(html(<Table columns={['Task']} caption="Queue">{null}</Table>), /scope="col"/)
  const tabs = html(<Tabs tabs={['Queue','Done']} label="Tasks" selected="Done" onSelect={noop}>Result</Tabs>)
  assert.match(tabs, /role="tabpanel"/)
  assert.match(tabs, /aria-selected="true" tabindex="0"/i)
  assert.match(tabs, /aria-selected="false" tabindex="-1"/i)
})
