from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import runpy
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
launcher = runpy.run_path(str(ROOT / 'bin/ltc-usage'))


class UsagePanelTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), launcher['Handler'])
        self.server.identity = 'test'
        self.server.index = Mock()
        self.server.index.snapshot.return_value = {'rows': []}
        self.server.panel = launcher['load_panel'](ROOT / 'usage/panel')
        thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def fetch(self, path, method='GET', headers=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            conn.request(method, path, headers=headers or {})
            reply = conn.getresponse()
            return reply.status, reply.headers, reply.read()
        finally:
            conn.close()

    def test_routes_and_rollback(self):
        for path in [*launcher['ROUTES'], '/health', '/api/usage', '/?renderer=shared', '/usage-panel/panel.css']:
            with self.subTest(path=path):
                code, headers, body = self.fetch(path)
                head, info, empty = self.fetch(path, 'HEAD')
                self.assertEqual((code, head, empty), (200, 200, b''))
                self.assertEqual(int(info['Content-Length']), len(body))
                self.assertEqual(headers['Content-Type'], info['Content-Type'])
        self.assertEqual(self.fetch('/favicon.ico')[0], 204)
        self.assertEqual(self.fetch('/api/usage')[2], b'{"rows":[]}')
        self.assertEqual(self.fetch('/?renderer=shared')[1]['X-LTC-Renderer'], 'shared')
        self.assertEqual(self.fetch('/usage-panel/manifest.json')[0], 404)
        self.assertEqual(self.fetch('/?renderer=shared', headers={'Host': 'outside.test'})[0], 403)
        self.assertEqual(self.fetch('/api/usage', 'POST')[0], 501)
        classic = self.fetch('/')[2]
        self.server.panel = None
        code, headers, page = self.fetch('/?renderer=shared')
        self.assertEqual((code, page, headers['X-LTC-Renderer']), (200, classic, 'classic-fallback'))
        self.assertEqual(self.fetch('/usage-panel/panel.css')[0], 404)

    def test_incomplete_corrupt_or_incompatible_pack(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name, body in [('panel.css', None), ('index.html', b'broken'),
                               ('manifest.json', b'{'), ('manifest.json', b'{"version":2}')]:
                with self.subTest(name=name, body=body):
                    shutil.copytree(ROOT / 'usage/panel', directory, dirs_exist_ok=True)
                    path = directory / name
                    if body is None:
                        path.unlink()
                    else:
                        path.write_bytes(body)
                    with self.assertRaises((OSError, ValueError)):
                        launcher['load_panel'](directory)
