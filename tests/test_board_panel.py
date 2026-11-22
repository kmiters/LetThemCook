from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from preview_board import fixture
from ltc_board import BoardServer, connect, lookup, select_project
import ltc_board_panel as panel


def model(doc):
    return json.loads(re.search(r'<script id="board-model" type="application/json">(.*?)</script>', doc).group(1))


class PanelTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = fixture(self.root, 30288)

    def read(self, route):
        with closing(connect(self.db)) as conn:
            status, (html, _) = lookup(conn, route, shared=True)
            return status, model(html)

    @contextmanager
    def serve(self):
        with BoardServer(self.db, 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join()

    def request(self, port, path, method='GET', headers=None):
        with closing(HTTPConnection('127.0.0.1', port, timeout=3)) as client:
            client.request(method, path, headers=headers or {})
            res = client.getresponse()
            return res.status, res.headers, res.read()

    def test_parity_scope_and_legacy(self):
        before = sha256(self.db.read_bytes()).digest()
        catalog = self.read('/')[1]['projects']
        self.assertEqual([p['total'] for p in catalog], [1, 7, 0])
        with closing(connect(self.db)) as conn:
            self.assertEqual(select_project(conn, None, self.root / 'atlas/maps')['id'], 1)
        board = self.read('/projects/1/')[1]
        self.assertEqual(board['total'], 7)
        self.assertEqual([len(lane) for lane in board['lanes'].values()], [2, 1, 1, 2])
        self.assertEqual(board['lanes']['blocked'][0]['member'], 'maps')
        self.assertEqual(board['lanes']['blocked'][0]['outcome'], 'Coastline tiles are ready for review.')
        for route in ('/projects/1', '/projects/1/tasks/18', '/projects/1/tasks/19'):
            status, data = self.read(route)
            self.assertNotIn('Archive inventory', str(data))
            self.assertNotIn('private-run-path', str(data))
            self.assertNotIn(str(self.root), str(data))
            self.assertEqual(status, 404 if route.endswith('/19') else 200)
        self.assertEqual(self.read('/projects/1/tasks/12')[1]['status'], 'cancelled')
        self.assertEqual(before, sha256(self.db.read_bytes()).digest())
        with closing(sqlite3.connect(self.db)) as conn:
            for table in ('project_members', 'cook_reports', 'task_briefs'):
                conn.execute('DROP TABLE ' + table)
            conn.commit()
        self.assertEqual(len(self.read('/projects/1/tasks/18')[1]['sections']), 1)
        self.assertIsNone(self.read('/projects/1')[1]['lanes']['blocked'][0]['member'])

    def test_empty_registry_and_live_revisions(self):
        route = '/projects/1/tasks/18'
        with closing(connect(self.db)) as conn:
            previous = lookup(conn, route, shared=True)[1][1]
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE cook_reports SET validation='Second review' WHERE id=1")
            conn.commit()
        with closing(connect(self.db)) as conn:
            shared, revision = lookup(conn, route, shared=True)[1]
            classic = lookup(conn, route)[1][0]
            self.assertNotEqual(revision, previous)
            for body in (shared, classic):
                self.assertIn('Second review', body)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('DELETE FROM projects')
            conn.commit()
        self.assertEqual(self.read('/')[1]['projects'], [])
        self.assertEqual(self.read(route)[0], 404)

    def test_literal_markup_links_and_foreign_run(self):
        literal = '</script><example>untrusted & text</example>'
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('UPDATE tasks SET title=?,description=? WHERE id=18', (literal,literal))
            conn.execute('UPDATE cook_reports SET outcome=?,review_url=?', (literal,'file:///private/example'))
            conn.execute("""INSERT INTO cook_runs (task_id,project_id,space,worktree,base,hc_session,name,profile,launch_state)
                VALUES(18,2,'archive','private','base','fixture','other','test','started')""")
            conn.execute("INSERT INTO cook_reports(run_id,outcome,validation,review_url) VALUES(2,'Foreign report','test','')")
            conn.commit()
        with closing(connect(self.db)) as conn:
            for path in ('/projects/1', '/projects/1/tasks/18'):
                body = lookup(conn, path, shared=True)[1][0]
                self.assertNotIn(literal, body)
                self.assertNotIn('Foreign report', body)
            data = model(body)
            self.assertEqual(data['title'], literal)
            self.assertIn('&lt;example&gt;', data['reports'][0]['outcome'])
            self.assertIsNone(data['reports'][0]['url'])
            self.assertNotIn('file://', body)

    def test_http_contract(self):
        with self.serve() as port:
            for path, expected in [('/',200),('/projects/1',200),('/projects/1/tasks/18/',200),
                                   ('/projects/1/tasks/19',404),('/projects/3',200)]:
                route = path + '?renderer=shared'
                status, headers, body = self.request(port, route)
                self.assertEqual((status, headers['X-LTC-Renderer']), (expected, 'shared'))
                hs, hh, hb = self.request(port, route, 'HEAD')
                self.assertEqual((hs, hh['ETag'], hh['Content-Length'], hb),
                                 (status, headers['ETag'], str(len(body)), b''))
                if expected == 200:
                    for method in ('GET','HEAD'):
                        self.assertEqual(self.request(port, route, method, {'If-None-Match':hh['ETag']})[0], 304)
                self.assertNotIn(b'board-model', self.request(port,path)[2])
            self.assertEqual(self.request(port,'/','GET',{'Host':'example.invalid'})[0], 403)
            self.assertEqual(self.request(port,'/projects/1','POST')[0], 501)
            self.assertEqual(self.request(port,'/board-panel/manifest.json')[0], 404)
            for name, (mime, _) in panel.FILES.items():
                status, headers, body = self.request(port, '/board-panel/' + name)
                self.assertEqual((status,headers.get_content_type()), (200,mime))
                self.assertTrue(body)
            self.db.rename(self.db.with_suffix('.offline'))
            for suffix in ('','?renderer=shared'):
                status, _, body = self.request(port,'/' + suffix)
                self.assertEqual(status,503)
                self.assertIn(b'Registry unavailable',body)
                self.assertNotIn(bytes(self.root), body)

    def test_missing_or_incompatible_pack(self):
        with patch.object(panel, 'PANEL', self.root):
            for manifest in (None, {'version':2,'files':{}}, {'version':1,'files':{'../example':'0'}},
                             {'version':1,'files':dict.fromkeys(panel.FILES,'incorrect')}):
                if manifest is not None:
                    (self.root / 'manifest.json').write_text(json.dumps(manifest))
                with self.serve() as port:
                    _, headers, body = self.request(port,'/projects/1/tasks/18?renderer=shared')
                    self.assertEqual(headers['X-LTC-Renderer'], 'classic-fallback')
                    self.assertEqual(body,self.request(port,'/projects/1/tasks/18')[2])
