"""Check both standalone samples with the local headless wrapper and bundled axe."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
from threading import Thread
from uuid import uuid4

PANELS = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='output of tests/preview_report.py')
    parser.add_argument('--browser', type=Path, default=PANELS.parent / 'bin/ltc-browser')
    args = parser.parse_args()
    session = 'ltc-report89-' + uuid4().hex[:12]
    print('Headless session', session, flush=True)

    def call(*command, script=None):
        result = subprocess.run([args.browser, session, *command], input=script, text=True,
                                capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return result.stdout.strip()

    axe = (PANELS / 'node_modules/axe-core/axe.min.js').read_text()
    audit = 'async () => {' + axe + """
      const results = await axe.run(document, {runOnly: {type: 'tag',
        values: ['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})
      return results.violations.map(v => v.id)
    }"""

    class Probe(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

        def log_message(self, *args):
            pass

    # DevTools network throttling need not change navigator.onLine. Check actual connectivity.
    server = HTTPServer(('127.0.0.1', 0), Probe)
    worker = Thread(target=server.serve_forever)
    worker.start()
    probe = ('async () => {try {return (await fetch("http://127.0.0.1:%d/", '
             '{cache:"no-store"})).ok} catch {return false}}' % server.server_port)
    try:
        call('open', (args.directory / 'classic.html').resolve().as_uri())
        if call('run', script='console.log(await page.eval(' + json.dumps(probe) + '))') != 'true':
            raise RuntimeError('Loopback connectivity probe unavailable before offline emulation')
        light_cards = {}
        for theme, viewport, zoom in [('light', '1100x900x1', 1), ('dark', '320x820x1', 1),
                                      ('light', '640x820x1', 2)]:
            call('emulate', '--color-scheme', theme, '--viewport', viewport, '--network', 'Offline')
            for arm in ('classic', 'shared'):
                url = (args.directory / (arm + '.html')).resolve().as_uri()
                script = f"""
await page.open({json.dumps(url)})
await page.wait('#validation-3')
await page.eval(() => document.documentElement.style.zoom = {zoom})
await page.press('Tab')
console.log(JSON.stringify(await page.eval(() => ({{
  width: innerWidth,
  theme: matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
  zoom: Number(getComputedStyle(document.documentElement).zoom),
  reflow: document.documentElement.scrollWidth <= innerWidth,
  focus: document.activeElement.matches('a:focus-visible') && getComputedStyle(document.activeElement).outlineStyle === 'solid',
  headings: [...document.querySelectorAll('h1,h2')].map(h => h.textContent),
  resources: performance.getEntriesByType('resource').map(r => r.name),
  scheme: getComputedStyle(document.querySelector('[data-slot="card"]')).backgroundColor
}}))))
console.log(JSON.stringify(await page.eval({json.dumps(audit)})))
console.log(await page.eval({json.dumps(probe)}))
"""
                result, violations, online = map(json.loads, call('run', script=script).splitlines())
                result['violations'] = violations
                result['online'] = online
                color = result.pop('scheme')
                if theme == 'light':
                    light_cards[arm] = color
                elif color == light_cards[arm]:
                    raise RuntimeError('Card color did not follow the dark preference')
                print(arm, theme, viewport, zoom, json.dumps(result), flush=True)
                if result != dict(online=False, width=int(viewport.split('x')[0]), theme=theme, zoom=zoom, reflow=True, focus=True,
                                  headings=['Package the local typefaces', 'Outcome', 'Validation'],
                                  resources=[], violations=[]):
                    raise RuntimeError('Unexpected offline accessibility or layout result')
                if zoom == 1:
                    call('screenshot', str((args.directory / f'{arm}-{theme}.png').resolve()), '--full-page')
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
        print(call('stop'), flush=True)


if __name__ == '__main__':
    main()
