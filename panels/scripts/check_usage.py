"""Compare real Usage renderers on tests/preview_usage.py's read-only sample."""
import argparse
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

FLOWS = """
function check(value, message) { if (!value) throw Error(message) }
const arms = []
for (const query of ['', '?renderer=shared']) {
  await page.open(origin + '/' + query)
  await page.wait('.recharts-surface rect[fill]')
  const states = await page.eval(() => {
    const el = id => document.getElementById(id)
    function choose(id, next) {
      el(id).value = next
      el(id).dispatchEvent(new Event('change', {bubbles:true}))
    }
    const results = []
    for (const model of Array.from(el('filter').options, o => o.value)) {
      choose('filter', model)
      for (const period of Array.from(el('period').options, o => o.value)) {
        choose('period', period)
        results.push([model, period, ...['average','current-period','pricing-status','day-total',
          'day-detail','models'].map(id => el(id).textContent), Array.from(el('day').options, o => o.value)])
      }
    }
    choose('filter','[]')
    choose('period','week')
    return results
  })
  check(states.some(([model, , price, , status, detail]) => model === '["Claude Code"]'
    && price === 'Brak wyceny' && status.includes('Niepełne dane') && detail.includes('brak ustalonej sumy')),
    'absent source has unknown coverage')
  check(JSON.stringify(states).includes('Brak wyceny'), 'unpriced model')
  check(JSON.stringify(states).includes('Częściowa wycena'), 'partial price')
  arms.push(states)
  await page.eval(async () => {
    const bar = document.querySelector('.recharts-surface rect[fill]')
    const box = bar.getBoundingClientRect()
    const event = {bubbles:true, clientX:box.x + box.width/2, clientY:box.y + box.height/2}
    bar.dispatchEvent(new MouseEvent('mousemove',event))
    await new Promise(done => requestAnimationFrame(done))
    bar.dispatchEvent(new MouseEvent('click',event))
    await new Promise(done => requestAnimationFrame(done))
  })
  check(await page.eval('document.querySelector("#day").selectedIndex') === 6, 'click first day')
  await page.eval(() => document.querySelector('.chart-frame').focus())
  for (const [key, index] of [['Home',6],['ArrowRight',5],['End',0],['ArrowLeft',1]]) {
    await page.press(key)
    check(await page.eval('document.querySelector("#day").selectedIndex') === index, 'chart ' + key)
  }
  await page.press('Escape')
  check(await page.eval('!document.querySelector(".keyboard-tip")'), 'dismiss tooltip')
}
check(JSON.stringify(arms[0]) === JSON.stringify(arms[1]), 'different numbers or ranges')
await page.eval(() => document.querySelector('#history-table summary').focus())
await page.press('Enter')
check(await page.eval(() => {
  const days = Array.from(document.querySelector('#day').options).reverse()
  const rows = [...document.querySelectorAll('#history-table tbody tr')]
  return days.length === rows.length && rows.every((row,i) => {
    const day = document.querySelector('#day')
    day.value = days[i].value
    day.dispatchEvent(new Event('change'))
    const total = document.querySelector('#day-total').textContent
    const [volume, coverage] = row.cells[1].textContent.split(' · ')
    const [price, partial, duplicate] = row.cells[2].textContent.split(' · ')
    const matchesVolume = volume === 'Niepełne dane' ? total.includes('brak ustalonej sumy') :
      volume === 'Brak obserwacji' ? total.includes('Brak zaobserwowanych liczników') :
      total.startsWith(volume + ' tokenów · ' + price)
    return row.cells[0].scope === 'row' && row.cells[0].textContent === day.value && matchesVolume &&
      (!coverage || total.includes(coverage)) && (!partial || total.includes(partial)) && !duplicate
  })
}), 'daily table vs chart detail')
await page.eval(() => {
  const fetchData = window.fetch
  window.fetch = () => { window.fetch = fetchData; return Promise.reject(Error('fixture outage')) }
  // Exercise the same refresh callback the minute timer uses.
  document.querySelector('#usage-error button').click()
})
await page.wait('#usage-error:not([hidden]) [role=alert]')
await page.eval(() => document.querySelector('#usage-error button').focus())
await page.press('Enter')
await page.wait('#usage-error[hidden] + #dashboard')
check(await page.eval('document.activeElement.id') === 'filter', 'retry focus')
await page.open(origin + '/?renderer=shared')
await page.wait('.chart-frame')
await page.press('Tab')
check(await page.eval('document.activeElement.className') === 'skip','skip link')
await page.press('Enter')
check(await page.eval('document.activeElement.id') === 'main','skip target')
await page.press('Tab')
check(await page.eval('document.activeElement.id') === 'filter','filter keyboard order')
await page.press('g')
check((await page.eval('document.querySelector("#filter").value')).includes('gpt-6.2-sol'),'model keyboard')
await page.press('Tab')
await page.press('m')
check(await page.eval('document.querySelector("#period").value') === 'month','period keyboard')
await page.eval(() => document.querySelector('.classic-link').focus())
await page.press('Enter')
await page.wait('.pilot-link')
check(await page.eval('location.search') === '', 'classic rollback')
console.log('Parity: ' + arms[0].length + ' filter-period combinations. Chart keys, table, error/retry, rollback passed.')
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin')
    parser.add_argument('--browser', required=True)
    parser.add_argument('--axe', type=Path, required=True)
    args = parser.parse_args()
    origin = urlsplit(args.origin)
    if origin.scheme != 'http' or origin.hostname != '127.0.0.1' or not origin.port:
        parser.error('expected a loopback preview URL')
    origin = f'http://127.0.0.1:{origin.port}'
    session = 'ltc-usage87-ui-' + uuid4().hex[:16]

    def call(*command, script=None):
        result = subprocess.run([args.browser, session, *command], input=script,
                                text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError((result.stdout + result.stderr).strip()[-2500:])
        return result.stdout.strip()

    audit = 'async () => {' + args.axe.read_text() + '''
    await document.fonts.ready
    const axeResult = await axe.run(document, {runOnly: {type:'tag', values:['wcag2a','wcag2aa','wcag21aa','wcag22aa']}})
    return {violations: axeResult.violations.map(v => [v.id,v.nodes.map(n=>n.target)]),
      external: performance.getEntriesByType('resource').filter(r => new URL(r.name).origin !== location.origin).length,
      overflow: document.documentElement.scrollWidth > innerWidth,
      font: [...document.fonts].some(f => f.family === 'Inter' && f.status === 'loaded'),
      chartRequests: performance.getEntriesByType('resource').filter(r=>r.name.endsWith('/usage-chart.js')).length}
    }'''
    try:
        print(call('run', script='const origin = ' + json.dumps(origin) + '\n' + FLOWS), flush=True)
        for scheme, size, zoom in [('light', '320x800x1', 1), ('dark', '1280x900x1', 1),
                                   ('light', '800x900x1', 2)]:
            call('emulate', '--color-scheme', scheme, '--viewport', size)
            script = f"""await page.open({json.dumps(origin + '/?renderer=shared')})
await page.wait('.recharts-surface rect[fill]')
await page.eval(() => {{
  document.documentElement.style.zoom = {zoom}
  document.querySelectorAll('details').forEach(node => node.open = true)
}})
console.log(JSON.stringify(await page.eval({json.dumps(audit)})))
"""
            results = json.loads(call('run', script=script))
            print(scheme, size, zoom, results, flush=True)
            if results != dict(violations=[], external=0, overflow=False, font=True, chartRequests=1):
                raise ValueError('Unexpected audit result')
    finally:
        call('stop')


if __name__ == '__main__':
    main()
