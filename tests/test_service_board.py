"""Exercise the managed board and its foreground route with a synthetic registry."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from test_project_services import CLI, ROOT, free_port


NAME = 'fixture.test.ts.net'
REVIEWER = 'approved@example.test'

# Simulate Serve preserving the browser authority and adding tailnet identity.
# The management process is real and owns both the board worker and this child.
TAILSCALE = '''
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import signal
import sys
from urllib.parse import urlsplit

root = Path(__file__).parent
route = root / 'active.json'
foreign = root / 'foreign.json'
args = sys.argv[1:]
if args == ['status', '--json']:
    print(json.dumps({
        'BackendState': 'Running', 'TUN': True, 'TailscaleIPs': ['100.64.0.42'],
        'CurrentTailnet': {'Name': 'fixture.test', 'MagicDNSSuffix': 'test.ts.net', 'MagicDNSEnabled': True},
        'Self': {'DNSName': 'fixture.test.ts.net.', 'Online': True},
    }))
elif args == ['debug', 'localapi', 'GET', 'serve-config']:
    scopes = json.loads(foreign.read_text())
    if route.exists():
        scopes.update(json.loads(route.read_text()))
    print(json.dumps({'Foreground': scopes}))
else:
    assert len(args) == 3 and args[0] == 'serve' and args[1].startswith('--http='), args
    port = int(args[1].split('=')[1])
    upstream = urlsplit(args[2])
    authority = f'fixture.test.ts.net:{port}'

    class Serve(BaseHTTPRequestHandler):
        def do_GET(self):
            headers = {'Host': self.headers['Host'], 'X-Forwarded-Host': self.headers['Host']}
            login = self.headers.get('X-Fixture-Login')
            if login:
                headers['Tailscale-User-Login'] = login
            for field in ('Origin', 'Tailscale-Funnel-Request'):
                if field in self.headers:
                    headers[field] = self.headers[field]
            with closing(HTTPConnection(upstream.hostname, upstream.port, timeout=4)) as target:
                target.request(self.command, upstream.path + self.path, headers=headers)
                with target.getresponse() as response:
                    self.send_response(response.status)
                    marker = response.getheader('X-LTC-Preview-Gate')
                    if marker:
                        self.send_header('X-LTC-Preview-Gate', marker)
                    self.end_headers()
                    self.wfile.write(response.read())

        do_HEAD = do_POST = do_GET

        def log_message(self, *_):
            pass

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with HTTPServer(('127.0.0.1', port), Serve) as server:
        config = {'TCP': {str(port): {'HTTP': True}},
                  'Web': {authority: {'Handlers': {'/': {'Proxy': args[2]}}}}}
        try:
            route.with_suffix('.tmp').write_text(json.dumps({str(server.server_port): config}))
            if route.exists():
                raise RuntimeError('Fixture already has an owned route')
            route.with_suffix('.tmp').replace(route)
            server.serve_forever()
        finally:
            route.unlink(missing_ok=True)
'''


@unittest.skipUnless(shutil.which('lsof'), 'lsof required')
class BoardServiceTest(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.tailport = free_port()
        while self.port == self.tailport:
            self.tailport = free_port()
        tmp = tempfile.TemporaryDirectory(prefix='ltc-board-service-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / 'registry.sqlite3'
        self.populate(self.db, 'Approved fixture board')
        self.ts = self.root / 'tailscale'
        self.ts.write_text(f'#!{sys.executable}\n{TAILSCALE}')
        self.ts.chmod(0o700)
        self.foreign = self.root / 'foreign.json'
        self.foreign.write_text('{}')
        self.route = self.root / 'active.json'
        self.profile = self.root / 'board.json'
        self.profile.write_text(json.dumps(dict(port=self.port, http_port=self.tailport, tailnet='fixture.test',
                                               reviewer_logins=[REVIEWER], startup_seconds=3)))
        self.manager = None
        self.addCleanup(self.shutdown)

    def populate(self, db, label):
        subprocess.run([ROOT / 'bin/ltc-db', '--db', db, 'project', 'list'], check=True, capture_output=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('INSERT INTO projects(id, name, path) VALUES (1, ?, ?)', (label, str(self.root)))

    def cli(self, *args, check=True):
        return subprocess.run([CLI, '--db', self.db, *args], check=check, capture_output=True, text=True)

    def launch(self):
        # Replace just the destination IP of the readiness dial. The fixture
        # models the Tailscale hop on loopback, without touching the live daemon.
        runner = """
import ltc_services, runpy, sys
from ltc_service_http import gate_probe
ltc_services.gate_probe = lambda name, address, port, **kw: gate_probe(name, '127.0.0.1', port, **kw)
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        env = dict(os.environ, PYTHONPATH=str(CLI.parent))
        self.manager = subprocess.Popen([sys.executable, '-c', runner, CLI, '--db', self.db,
                                         'run', '--tailscale', self.ts], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def shutdown(self):
        if self.manager and self.manager.poll() is None:
            self.manager.terminate()
            self.manager.wait(timeout=15)

    def wait_for(self, predicate):
        end = time.monotonic() + 15
        row = None
        while time.monotonic() < end:
            row, = json.loads(self.cli('status').stdout)['services']
            if predicate(row):
                return row
            time.sleep(0.1)
        self.fail(f'Board did not converge: {row!r}')

    def get(self, port, *, path='/', method='GET', headers=None):
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=5)) as client:
            client.request(method, path, headers=headers or {})
            with client.getresponse() as reply:
                return reply.status, reply.read()

    def test_own_route_authentication_restarts_and_withdrawal(self):
        self.cli('board', '--profile', self.profile)
        self.cli('board', '--profile', self.profile)
        self.foreign.write_text(json.dumps({'foreign': {'TCP': {'443': {'HTTPS': True}}}}))
        foreign = self.foreign.read_bytes()
        self.launch()
        first = self.wait_for(lambda row: row['state'] == 'ready')
        self.assertEqual(first['generation'], 1)
        self.assertEqual(first['url'], f'http://{NAME}:{self.tailport}/')
        self.assertEqual(self.get(self.port, headers={'Host': f'{NAME}:{self.tailport}'})[0], 403)
        authority = {'Host': f'{NAME}:{self.tailport}'}
        granted = {**authority, 'X-Fixture-Login': REVIEWER}
        status, content = self.get(self.tailport, headers=granted)
        self.assertEqual(status, 200)
        self.assertIn(b'Approved fixture board', content)
        self.assertEqual(self.get(self.tailport, path='/projects/1', headers=granted)[0], 200)
        self.assertEqual(self.get(self.tailport, path='/board.css', method='HEAD', headers=granted), (200, b''))
        for headers in (authority, {**authority, 'X-Fixture-Login': 'other@example.test'},
                        {**granted, 'Host': 'wrong.example.test'}, {**granted, 'Origin': 'http://wrong.test'},
                        {**granted, 'Tailscale-Funnel-Request': '?1'},
                        {**authority, 'Tailscale-User-Login': REVIEWER}):
            with self.subTest(headers=headers):
                self.assertEqual(self.get(self.tailport, headers=headers)[0], 403)
        self.assertEqual(self.get(self.tailport, method='POST', headers=granted)[0], 405)
        self.assertEqual(self.get(self.tailport, path='/health', headers=granted)[0], 404)
        old_route = self.route.read_bytes()
        self.shutdown()
        self.assertFalse(self.route.exists())
        with self.assertRaises(OSError):
            self.get(self.port)
        self.launch()
        resumed = self.wait_for(lambda row: row['state'] == 'ready' and row['pid'] != first['pid'])
        self.assertEqual(resumed['url'], first['url'])
        self.assertNotEqual(self.route.read_bytes(), old_route)
        self.assertEqual(self.get(self.tailport, headers=granted)[0], 200)

        alternative = self.root / 'other.sqlite3'
        self.populate(alternative, 'Unapproved registry')
        alternative.replace(self.db)
        try:
            denied, body = self.get(self.tailport, headers=granted)
            self.assertEqual(denied, 502)
            self.assertNotIn(b'Unapproved registry', body)
        except ConnectionRefusedError:
            pass  # The manager may already have withdrawn the route.
        blocked = self.wait_for(lambda row: row['state'] == 'unavailable')
        self.assertIn('registry identity changed', blocked['problem'])
        self.assertFalse(self.route.exists())
        self.assertEqual(self.foreign.read_bytes(), foreign)

    def test_foreign_route_is_preserved_and_profile_requires_reviewers(self):
        bad = self.root / 'bad.json'
        data = json.loads(self.profile.read_text())
        bad.write_text(json.dumps({**data, 'reviewer_logins': []}))
        self.assertIn('reviewer_logins', self.cli('board', '--profile', bad, check=False).stderr)
        bad.write_text(json.dumps({**data, 'interactive': {}}))
        self.assertIn('Invalid board profile', self.cli('board', '--profile', bad, check=False).stderr)
        self.assertFalse(self.db.with_name(self.db.name + '.services.sqlite3').exists())
        self.foreign.write_text(json.dumps({'foreign': {'TCP': {str(self.tailport): {'HTTP': True}}}}))
        expected = self.foreign.read_bytes()
        self.cli('board', '--profile', self.profile)
        self.launch()
        local = self.wait_for(lambda row: row['state'] == 'local_only')
        self.assertIn('already uses port', local['problem'])
        self.assertIsNone(local['url'])
        self.assertEqual(self.get(self.port)[0], 200)
        self.cli('stop', 'board')
        self.wait_for(lambda row: row['state'] == 'stopped')
        self.assertFalse(self.route.exists())
        self.assertEqual(self.foreign.read_bytes(), expected)

    def test_existing_loopback_board_is_never_adopted_or_stopped(self):
        self.cli('board', '--profile', self.profile)
        with closing(socket.socket()) as existing:
            existing.bind(('127.0.0.1', self.port))
            existing.listen()
            self.launch()
            blocked = self.wait_for(lambda row: row['state'] == 'unavailable')
            self.assertIn('Local TCP listener already uses board port', blocked['problem'])
            self.assertIsNone(blocked['url'])
            self.assertFalse(self.route.exists())
            self.cli('stop', 'board')
            self.wait_for(lambda row: row['state'] == 'stopped')
            with socket.create_connection(('127.0.0.1', self.port), timeout=2):
                pass
