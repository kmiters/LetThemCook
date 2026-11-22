from contextlib import redirect_stderr
from hashlib import sha256
from html.parser import HTMLParser
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import ltc_lavish_report as report


class Document(HTMLParser):
    """Read visible field text and allow only inert elements and the optional review link."""

    def __init__(self, html):
        super().__init__()
        self.ids = []
        self.links = []
        self.times = []
        self.text = []
        self.css = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag not in {'html', 'head', 'meta', 'title', 'style', 'body', 'main', 'header', 'footer',
                       'div', 'section', 'span', 'h1', 'h2', 'p', 'br', 'a', 'time'}:
            raise AssertionError(tag)
        attrs = dict(attrs)
        if any(key.startswith('on') or key in {'src', 'srcset', 'style', 'http-equiv'} for key in attrs):
            raise AssertionError(attrs)
        if 'id' in attrs:
            self.ids.append(attrs['id'])
        if tag == 'a':
            self.links.append((attrs['href'], attrs['target'], attrs['rel']))
        if tag == 'time':
            self.times.append(attrs['datetime'])
        self.css = tag == 'style'

    def handle_endtag(self, tag):
        if tag == 'style':
            self.css = False

    def handle_data(self, text):
        if self.css:
            if 'url(' in text.lower() or '@import' in text.lower():
                raise AssertionError('Unexpected CSS resource')
        elif text.strip():
            self.text.append(text)


class ReportPanelTest(unittest.TestCase):
    row = dict(task_id=17, run_id=23, report_id=42, title='Foldout <guide> & atlas',
               outcome='**Ready** {{review_link}}\n\n  <img onerror=alert(1)>',
               validation='[map](https://example.test)\n' + 'ą' * 4000,
               created_at='2026-10-19 15:24:17', review_url='https://example.test/map?q=1&n="2"')

    def compare(self, row, member=None):
        classic = Document(report.render_report(row, 'Atlas & Co.', member))
        html = report.render_report(row, 'Atlas & Co.', member, 'shared')
        self.assertIn('<main class="report">', html)
        shared = Document(html)
        self.assertEqual(classic.text, shared.text)
        self.assertEqual(classic.ids, shared.ids)
        self.assertEqual(classic.links, shared.links)
        self.assertEqual(classic.times, shared.times)
        return shared

    def test_literal_contract(self):
        view = self.compare(self.row, 'Print <A>')
        self.assertEqual(view.ids, ['outcome-title', 'outcome-1', 'outcome-3',
                                    'validation-title', 'validation-1', 'validation-2'])
        self.assertEqual(view.times, ['2026-10-19T15:24:17Z'])
        self.assertEqual(view.links, [(self.row['review_url'], '_blank', 'noopener noreferrer')])
        for text in ('**Ready** {{review_link}}', '  <img onerror=alert(1)>',
                     '[map](https://example.test)', 'ą' * 4000, 'Atlas & Co. / Print <A>'):
            self.assertIn(text, view.text)

    def test_missing_and_historical_values(self):
        for fields in ({}, dict(title=None, outcome=None, validation=' \n\n', review_url=None)):
            self.assertEqual(self.compare(fields).ids, ['outcome-title', 'validation-title'])
        row = dict(self.row, title='</title><script>bad()</script>', task_id='<img>',
                   created_at='unknown <date>', review_url='')
        view = self.compare(row)
        self.assertFalse(view.times)
        self.assertIn('unknown <date>', view.text)
        self.assertIn('Task #<img>', view.text)

    def test_invalid_review_links_are_omitted(self):
        for url in ('javascript:alert(1)', 'https://u:p@example.test/', 'data:text/html,hello',
                    '//example.test', 'file:///tmp/x', 'https://bad:bad', 'https://bad:65536',
                    'https://bad:0', 'https://bad\\host', 'https://bad\nhost'):
            with self.subTest(url=url):
                self.assertFalse(self.compare(dict(self.row, review_url=url)).links)

    def test_classic_default_and_fallback(self):
        classic = report.render_report(self.row, 'Atlas', None)
        with tempfile.TemporaryDirectory() as temp, patch.object(report, 'PANEL', Path(temp)):
            self.assertEqual(classic, report.render_report(self.row, 'Atlas', None, 'classic'))
            def fallback():
                with redirect_stderr(StringIO()) as err:
                    self.assertEqual(classic, report.render_report(self.row, 'Atlas', None, 'shared'))
                self.assertIn('Using classic renderer', err.getvalue())
            fallback()
            content = b'{{unknown}}'
            (Path(temp) / 'report.template.html').write_bytes(content)
            for manifest in ('invalid', '[]', '{"version":2}', json.dumps({
                'version': 1, 'files': {'report.template.html': 'stale'}}), json.dumps({
                'version': 1, 'files': {'report.template.html': sha256(content).hexdigest()}})):
                (Path(temp) / 'manifest.json').write_text(manifest)
                fallback()
