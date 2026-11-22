import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup } from 'react-dom/server'
import { BoardPilot, type BoardModel } from './board-pilot'

const project = {id: '9007199254740993', name: 'Atlas'}
const ticket = {id: '42', title: '<sample>', excerpt: 'Coastline', updated: '2026-11-20', outcome: '', member: 'maps'}
function render(model: BoardModel) { return renderToStaticMarkup(<BoardPilot model={model}/>) }

test('lanes retain four labelled groups, precise addresses, total and empty states', () => {
  const html = render({view:'board', title:'Atlas', project, projects:[project], total:2, space:null,
    supervisor:'Chef', supervisorLabel:'Chef @ Atlas',
    description:'Guide', lanes:{todo:[ticket], blocked:[], in_progress:[], done:[]}})
  assert.equal((html.match(/class="lane"/g) ?? []).length, 4)
  assert.match(html, /<strong>2<\/strong> registered tasks/)
  assert.match(html, /Chef @ Atlas/)
  assert.match(html, /href="\/projects\/9007199254740993\/tasks\/42\?renderer=shared"/)
  assert.match(html, /<strong>&lt;sample&gt;<\/strong>/)
  assert.equal((html.match(/No tasks here/g) ?? []).length, 3)
})

test('task retains navigation, accessible status, sections, and review link', () => {
  const html = render({view:'task', title:ticket.title, project, projects:[project], id:ticket.id,
    supervisor:'Boss', supervisorLabel:'Boss @ Let Them Cook',
    status:'cancelled', updated:ticket.updated, member:'maps', sections:[{title:'Scope',markup:'<p>Atlas</p>'}],
    reports:[{run:'1',created:ticket.updated,outcome:'<p>Ready</p>',validation:'<p>OK</p>',url:'http://127.0.0.1/'}]})
  assert.match(html, /aria-current="location"/)
  assert.match(html, /Cancelled/)
  assert.match(html, /Boss @ Let Them Cook/)
  assert.match(html, /<h2>Scope<\/h2>/)
  assert.match(html, /href="http:\/\/127.0.0.1\/">Open review/)
  assert.match(html, /href="#main">Skip to content/)
  assert.match(html, /Open classic view/)
})
