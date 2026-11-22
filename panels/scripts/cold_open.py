"""Compare navigation-to-LCP in fresh headless Chrome profiles on one sample."""
import argparse
import json
import math
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

RUN = """
await page.open(URL)
await page.wait(SELECTOR)
const result = await page.eval(async () => {
  await document.fonts.ready
  return await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('No LCP sample')), 3000)
    const observer = new PerformanceObserver(list => {
      clearTimeout(timer)
      observer.disconnect()
      resolve(list.getEntries().at(-1).startTime)
    })
    observer.observe({type: 'largest-contentful-paint', buffered: true})
  })
})
console.log(JSON.stringify(result))
"""


def measure(browser, origin, arm):
    session = 'ltc-panel-cold-' + uuid4().hex[:16]
    shared = arm == 'shared'
    url = origin + '/projects/1' + ('?renderer=shared' if shared else '')
    script = RUN.replace('URL', json.dumps(url)).replace('SELECTOR', json.dumps('tbody tr' if shared else '.ticket'))
    try:
        result = subprocess.run([browser, session, 'run'], input=script, text=True, check=True,
                                stdout=subprocess.PIPE, timeout=90)
        return float(result.stdout.strip())
    finally:
        subprocess.run([browser, session, 'stop'], check=True, capture_output=True, timeout=30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin', help='loopback origin printed by preview.py')
    parser.add_argument('--browser', default=Path(__file__).resolve().parents[2] / 'bin/ltc-browser')
    parser.add_argument('--pairs', type=int, default=10)
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or args.pairs < 1:
        parser.error('expected http://127.0.0.1:PORT and at least one pair')
    samples = {'classic': [], 'shared': []}
    for index in range(args.pairs):
        for arm in (list(samples) if index % 2 == 0 else reversed(samples)):
            elapsed = measure(args.browser, f'http://127.0.0.1:{url.port}', arm)
            samples[arm].append(elapsed)
        print(f'Pair {index + 1}: {samples["classic"][-1]:g} / {samples["shared"][-1]:g} ms', flush=True)
    p90 = {arm: sorted(values)[math.ceil(len(values) * .9) - 1] for arm, values in samples.items()}
    ceiling = p90['classic'] + max(.1 * p90['classic'], 100)
    print(json.dumps(dict(samples=samples, p90=p90, ceiling=ceiling)))
    return int(p90['shared'] > ceiling)


if __name__ == '__main__':
    raise SystemExit(main())
