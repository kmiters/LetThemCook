"""Compare the real board routes in a disposable named headless session."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit
from uuid import uuid4

PANELS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PANELS.parent / 'tests'))
from preview_board import BoardServer, fixture

FLOWS = """
function check(ok, label) { if (!ok) throw Error(label) }
const routes = ['/', '/projects/1', '/projects/1/tasks/18', '/projects/1/tasks/12', '/projects/3', '/projects/1/tasks/19']
for (const path of routes) {
  const arms = []
  for (const shared of [false, true]) {
    await page.open(origin + path + (shared ? '?renderer=shared' : ''))
    await page.wait(shared ? '#main' : 'main')
    arms.push(await page.eval(() => ({
      title: document.querySelector('h1').textContent,
      nav: [...document.querySelectorAll('nav a')].map(a=>[a.textContent,a.pathname,a.getAttribute('aria-current')]),
      tickets: [...document.querySelectorAll('.ticket')].map(a=>[a.pathname,a.querySelector('strong').textContent]),
      review: [...document.querySelectorAll('main a')].filter(a=>a.textContent==='Open review').map(a=>a.href),
      sections: [...document.querySelectorAll('main h2')].map(h=>h.textContent.trim()).filter(h=>h !== 'No records')
    })))
  }
  // Lane headings include counts with different whitespace in the two renderers.
  for (const arm of arms) arm.sections = arm.sections.map(s=>s.replace(/\\s+/g,''))
  check(JSON.stringify(arms[0]) === JSON.stringify(arms[1]), 'Parity at ' + path + ': ' + JSON.stringify(arms))
}
await page.open(origin + '/?renderer=shared')
await page.wait('#main')
await page.press('Tab')
check(await page.eval(() => document.activeElement.className === 'skip'), 'skip focus')
await page.press('Enter')
check(await page.eval(() => document.activeElement.id === 'main'), 'skip target')
await page.press('Tab')
await page.press('Tab')
await page.press('Enter')
await page.wait('.ticket')
check(await page.eval(() => location.pathname === '/projects/1'), 'open Atlas with keyboard')
await page.eval(() => document.querySelector('a.ticket[href*="/18?"]').focus())
await page.press('Enter')
await page.wait('.review-link')
check(await page.eval(() => document.querySelector('main').textContent.includes('maps')), 'member context')
await page.eval(() => document.querySelector('footer a').focus())
await page.press('Enter')
await page.wait('.brief')
check(await page.eval(() => location.pathname === '/projects/1/tasks/18'), 'rollback on same task')
console.log('Both renderers: six routes, navigation, headings, task and review links. Keyboard project/task flow and rollback passed.')
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin')
    parser.add_argument('--browser', required=True)
    parser.add_argument('--screens', type=Path)
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if url.hostname != '127.0.0.1' or url.scheme != 'http' or not url.port:
        parser.error('expected loopback origin')
    origin = f'http://127.0.0.1:{url.port}'
    session = 'ltc-board88-ui-' + uuid4().hex[:16]

    def call(*command, script=None):
        result = subprocess.run([args.browser, session, *command], input=script, text=True,
                                capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError((result.stderr + result.stdout)[-2200:])
        return result.stdout.strip()

    axe = (PANELS / 'node_modules/axe-core/axe.min.js').read_text()
    audit = 'async () => {' + axe + """
      await document.fonts.ready
      const result = await axe.run(document,{runOnly:{type:'tag',values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})
      return {violations:result.violations.map(v=>[v.id,v.nodes.map(n=>n.target)]),
        external:performance.getEntriesByType('resource').filter(r=>/^https?:/.test(r.name) && new URL(r.name).origin!==location.origin).length,
        overflow:document.documentElement.scrollWidth>innerWidth,
        font:[...document.fonts].some(f=>f.family==='Inter' && f.status==='loaded')}
    }"""
    try:
        print(call('run', script='const origin = ' + json.dumps(origin) + '\n' + FLOWS), flush=True)
        # Serve an absent private fixture, then restore it and retry by keyboard.
        with tempfile.TemporaryDirectory(prefix='ltc-board88-retry-') as tmp:
            root = Path(tmp).resolve()
            with BoardServer(root / 'registry.sqlite', 0) as recovery:
                thread = threading.Thread(target=recovery.serve_forever)
                thread.start()
                try:
                    address = f'http://127.0.0.1:{recovery.server_port}/projects/1'
                    call('run', script=f'await page.open({json.dumps(address)})\nawait page.wait("h1")\n'
                         'if (await page.eval(() => document.querySelector("h1").textContent) !== "Registry unavailable") throw Error("Classic 503")')
                    call('run', script=f'await page.open({json.dumps(address + "?renderer=shared")})\n'
                         'await page.wait("[role=alert]")\nawait page.eval(() => document.querySelector("button").focus())')
                    fixture(root, recovery.server_port)
                    call('run', script='await page.press("Enter")\nawait page.wait(".ticket")')
                    print('Registry unavailable in both arms. Keyboard retry restored the shared board.', flush=True)
                finally:
                    recovery.shutdown()
                    thread.join()
        for scheme, size, zoom in [('light','320x800x1',1), ('dark','1280x900x1',1), ('light','800x900x1',2)]:
            call('emulate', '--color-scheme', scheme, '--viewport', size)
            for name, path in [('projects','/'),('board','/projects/1'),('task','/projects/1/tasks/18'),
                               ('empty','/projects/3'),('missing','/projects/1/tasks/19')]:
                script = (f'await page.open({json.dumps(origin + path + "?renderer=shared")})\n'
                          f'await page.wait("#main")\nawait page.eval(() => document.documentElement.style.zoom = {zoom})\n'
                          f'console.log(JSON.stringify(await page.eval({json.dumps(audit)})))')
                result = json.loads(call('run', script=script))
                print(name, scheme, size, zoom, result, flush=True)
                if result != dict(violations=[], external=0, overflow=False, font=True):
                    raise ValueError('Unexpected audit result')
                if args.screens and name in ('board','task') and zoom == 1:
                    call('screenshot', str(args.screens / f'{session}-{name}-{scheme}.png'))
    finally:
        call('stop')


if __name__ == '__main__':
    main()
