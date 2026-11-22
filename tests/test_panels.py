from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest

PANELS = Path(__file__).resolve().parents[1] / 'panels'
sys.path.insert(0, str(PANELS))
import preview
from ltc_board import STATUS_LABELS


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), preview.Preview)
        self.server.db = preview.fixture_db()
        self.server.bundle = preview.load_bundle(PANELS / 'dist')
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.db.close)
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, method='GET', **headers):
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as client:
            client.request(method, path, headers=headers)
            response = client.getresponse()
            return response.status, response.headers, response.read()

    def test_distribution_matches_lock_and_only_serves_named_assets(self):
        files = json.loads((PANELS / 'dist/manifest.json').read_text())['files']
        actual = {p.relative_to(PANELS / 'dist').as_posix() for p in (PANELS / 'dist').rglob('*') if p.is_file()}
        self.assertEqual(set(files) | {'manifest.json'}, actual)
        for path, digest in files.items():
            if not path.startswith('assets/'):
                continue
            status, headers, body = self.request('/' + path)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'].split(';')[0], preview.TYPES[Path(path).suffix])
            self.assertIn('immutable', headers['Cache-Control'])
            self.assertEqual(sha256(body).hexdigest(), digest)
            status, head, empty = self.request('/' + path, 'HEAD')
            self.assertEqual((status, head['Content-Length'], empty), (200, str(len(body)), b''))
        for path in ['/assets/../package.json', '/manifest.json', '/samples/report.json']:
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request('/', Host='untrusted.example')[0], 403)
        self.assertEqual(self.request('/samples/project.json', 'POST')[0], 501)
        with self.assertRaises(sqlite3.OperationalError):
            self.server.db.execute('DELETE FROM tasks')

    def test_same_fixture_legacy_routes_and_fallback(self):
        status, headers, body = self.request('/samples/project.json')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), preview.fixture('project.json'))
        data = json.loads(body)
        classic = self.request('/projects/1')
        self.assertIn(b'7<span class="visually-hidden"> registered tasks', classic[2])
        self.assertEqual(self.request('/projects/1', 'HEAD', **{'If-None-Match': classic[1]['ETag']})[0], 304)
        self.assertIn(data['name'].encode(), self.request('/')[2])
        for task in data['tasks']:
            detail = self.request('/projects/1/tasks/' + str(task['id']))
            self.assertIn(STATUS_LABELS[task['status']].encode(), detail[2])
        self.assertEqual(self.request('/projects/2/tasks/18')[0], 404)
        shared = '/projects/1?renderer=shared'
        self.assertIn(b'type="module"', self.request(shared)[2])
        self.server.bundle = {}
        status, headers, body = self.request(shared)
        self.assertEqual((status, headers['X-LTC-Renderer'], body), (200, 'classic-fallback', classic[2]))
        self.assertEqual(self.request('/samples/usage')[0], 503)

    def test_reject_mismatched_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / 'dist'
            shutil.copytree(PANELS / 'dist', dist)
            (dist / 'board.html').write_bytes(b'stale')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                preview.load_bundle(dist)
            (dist / 'board.html').unlink()
            with self.assertRaises(FileNotFoundError):
                preview.load_bundle(dist)

    def test_static_report_keeps_ids_and_escapes_values(self):
        data = dict(preview.fixture('report.json'), outcome='<b>{{title}}</b>\nDone')
        body = preview.render_sample(self.server.bundle['report.template.html'], data)
        self.assertIn(b'id="outcome-1">&lt;b&gt;{{title}}&lt;/b&gt;', body)
        for marker in (b'outcome-title', b'validation-title', b'outcome-2', b'validation-1'):
            self.assertIn(b'id="' + marker + b'"', body)
        self.assertNotIn(b'<script', body)
        self.assertNotIn(b'src=', body)
        self.assertEqual(self.request('/samples/report', 'HEAD')[0], 200)
