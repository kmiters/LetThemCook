"""Exercise the shipped sample through the assigned headless browser wrapper."""
import argparse
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

PANELS = Path(__file__).resolve().parents[1]
FLOWS = """
function check(ok, message) { if (!ok) throw Error(message) }
async function content(selector) { await page.wait(selector); return page.eval('document.body.innerText') }
await page.open(origin + '/projects/1?renderer=shared')
await page.wait('tbody tr')
await page.press('Tab')
check(await page.eval(() => document.activeElement.className === 'skip'), 'Skip link')
await page.press('Enter')
check(await page.eval(() => document.activeElement.id === 'main'), 'Skip target')
await page.press('Tab')
check(await page.eval(() => document.activeElement.tagName === 'SELECT'), 'State selector focus')
await page.press('Tab')
check(await page.eval(() => document.activeElement.getAttribute('role') === 'tab'), 'Tab focus')
await page.press('ArrowRight')
check((await content('tbody')).includes('Package the local typefaces'), 'Completed tasks')
await page.press('End')
check((await content('tbody')).includes('Produce a foldout insert'), 'Cancelled tasks')
await page.press('Home')
await page.press('Tab')
await page.press('Tab')
await page.press('Enter')
await page.wait('article.brief')
check(await page.eval(() => location.pathname === '/projects/1/tasks/18'), 'Classic task detail')
for (const [path, extra] of [['/projects/1?renderer=shared',false],['/samples/usage',true]]) {
  // A new document resets native select typeahead between independent scenarios.
  for (const [key, state, selector, expected] of [
    ['e','empty','[role=status]','No records'], ['l','loading','[role=status]','Reading sample data'],
    ['u','error','[role=alert]','Data unavailable']]) {
    await page.open(origin + path)
    await page.wait('tbody')
    await page.eval(() => document.querySelector('select').focus())
    await page.press(key)
    const actual = await page.eval(() => document.querySelector('select').value)
    check(actual === state, 'Expected ' + state + ' option, selected ' + actual)
    check((await content(selector)).includes(expected), 'State ' + state + ' content')
  }
  await page.press('Tab')
  await page.press('Enter')
  await page.wait('tbody')
  if (extra) {
    await page.open(origin + path)
    await page.wait('tbody')
    await page.eval(() => document.querySelector('select').focus())
    await page.press('p')
    check((await content('.pricing')).includes('Unpriced'), 'Partial pricing')
  }
}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin')
    parser.add_argument('--browser', default=PANELS.parent / 'bin/ltc-browser')
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port:
        parser.error('expected http://127.0.0.1:PORT')
    origin = f'http://127.0.0.1:{url.port}'
    session = 'ltc-panel-ui-' + uuid4().hex[:16]

    def call(*arguments, script=None):
        result = subprocess.run([args.browser, session, *arguments], input=script, text=True,
                                capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError((result.stdout + result.stderr).strip())
        return result.stdout.strip()

    axe = (PANELS / 'node_modules/axe-core/axe.min.js').read_text()
    audit = 'async () => {' + axe + '''
    const result = await axe.run(document, {runOnly: {type:'tag', values:['wcag2a','wcag2aa','wcag21aa','wcag22aa']}})
    await document.fonts.ready
    return { violations: result.violations.map(v => v.id), overflow: document.documentElement.scrollWidth > innerWidth,
      external: performance.getEntriesByType('resource').filter(r => /^https?:/.test(r.name) && new URL(r.name).origin !== location.origin).length,
      font: [...document.fonts].some(f => f.family === 'Inter' && f.status === 'loaded') }
    }'''
    try:
        call('run', script='const origin = ' + json.dumps(origin) + '\n' + FLOWS)
        for scheme, viewport in [('light', '320x800x1'), ('dark', '1200x900x1')]:
            call('emulate', '--color-scheme', scheme, '--viewport', viewport)
            for path, ready in [('/projects/1?renderer=shared', 'tbody'), ('/samples/usage', 'tbody'),
                                ('/samples/report', '#validation-1')]:
                script = (f'await page.open({json.dumps(origin + path)})\nawait page.wait({json.dumps(ready)})\n'
                          f'console.log(JSON.stringify(await page.eval({json.dumps(audit)})))')
                result = json.loads(call('run', script=script))
                print(scheme, path, result, flush=True)
                if result != dict(violations=[], overflow=False, external=0, font=path != '/samples/report'):
                    raise ValueError('Unexpected audit result')
    finally:
        call('stop')


if __name__ == '__main__':
    main()
