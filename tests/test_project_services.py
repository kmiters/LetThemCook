"""Isolated end-to-end service CLI and process ownership checks."""
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'bin/ltc-services'
sys.path.insert(0, str(ROOT / 'bin'))
from ltc_service_runtime import route_entries, verified_route  # noqa: E402


APP = '''
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = Path('revision.txt').read_bytes()
        body = payload if self.path != '/font.woff2' else b'wOF2fixture'
        status = 503 if (self.path == '/health' and payload == b'bad') else 200
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

HTTPServer((sys.argv[1], int(sys.argv[2])), Handler).serve_forever()
'''


def free_port():
    with closing(socket.socket()) as sock:
        try:
            sock.bind(('127.0.0.1', 0))
        except PermissionError as error:
            raise unittest.SkipTest('Tests require loopback socket permission') from error
        return sock.getsockname()[1]


class RouteConfigTest(unittest.TestCase):
    def test_only_exact_foreground_https_route_is_accepted(self):
        host = 'fixture.test.ts.net'
        port = 9443
        route = {'TCP': {'9443': {'HTTPS': True}},
                   'Web': {f'{host}:9443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:39001'}}}}}
        config = {'Foreground': {'mine': route, 'others': {'TCP': {'8443': {'TCPForward': 'localhost:5'}}}}}
        self.assertEqual(verified_route(config, host, port, 39001), 'mine')
        config['AllowFunnel'] = {f'{host}:9443': True}
        self.assertEqual(len(list(route_entries(config, port))), 2)
        with self.assertRaises(ValueError):
            verified_route(config, host, port, 39001)
        with self.assertRaises(ValueError):
            verified_route(route, host, port, 39001)
        with self.assertRaises(ValueError):
            verified_route({'Foreground': {'mine': route}}, host, port, 39002)


@unittest.skipUnless(shutil.which('lsof'), 'lsof required')
class ServiceCLITest(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        scratch = tempfile.TemporaryDirectory(prefix='ltc-test-services-104-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.db = self.root / 'registry.sqlite3'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Service Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'serve.py').write_text(APP)
        self.good = self.commit('good')
        self.cli_db('project', 'list')
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO projects(id, name, path) VALUES (1, 'Fixture', ?)", (str(self.repo),))
            conn.execute("INSERT INTO tasks(id, project_id, title) VALUES (104, 1, 'Preview fixture')")
        self.profile = self.root / 'service.json'
        self.settings = {
            'argv': [sys.executable, 'serve.py', '{host}', '{port}'], 'port': self.port,
            'health': '/health', 'fonts': ['/font.woff2'], 'startup_seconds': 1,
        }
        self.profile.write_text(json.dumps(self.settings))
        self.ts = self.root / 'tailscale-fixture'
        self.ts.write_text('#!' + sys.executable + '\nimport sys\n'
                           'assert sys.argv[1:] == ["status", "--json"]\n'
                           'print(\'{"BackendState":"Stopped"}\')\n')
        self.ts.chmod(0o700)
        self.manager = None
        self.addCleanup(self.shutdown)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], stderr=subprocess.PIPE, text=True).strip()

    def commit(self, label):
        (self.repo / 'revision.txt').write_text(label)
        self.git('add', '.')
        self.git('commit', '-m', label)
        return self.git('rev-parse', 'HEAD')

    def cli_db(self, *args):
        subprocess.run([ROOT / 'bin/ltc-db', '--db', self.db, *args], check=True, capture_output=True)

    def command(self, *args, check=True):
        return subprocess.run([CLI, '--db', self.db, *args], check=check, capture_output=True, text=True)

    def launch(self):
        self.manager = subprocess.Popen([CLI, '--db', self.db, 'run', '--tailscale', self.ts],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def shutdown(self):
        if self.manager and self.manager.poll() is None:
            self.manager.terminate()
            self.manager.wait(timeout=15)

    def slots(self):
        return json.loads(self.command('status').stdout)['services']

    def wait_for(self, expected, *, timeout=18):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            services = self.slots()
            for entry in services:
                if expected(entry):
                    return entry
            time.sleep(0.1)
        self.fail(f'service status did not converge: {self.slots()!r}')

    def curl(self, path='/'):
        return subprocess.check_output(
            ['curl', '--noproxy', '*', '-fsS', '--max-time', '3', f'http://127.0.0.1:{self.port}{path}'])

    def closed(self, port=None):
        with closing(socket.socket()) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(('127.0.0.1', port or self.port)) != 0

    def wait_closed(self, entry, port=None):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            result = subprocess.run(['lsof', '-t', '-g', str(entry['pid'])], capture_output=True)
            if not result.stdout and self.closed(port):
                return
            time.sleep(0.1)
        self.fail('Owned process group or endpoint did not close')

    def deploy(self, commit, **kwargs):
        return self.command('deploy', '1', 'main', commit, '--profile', self.profile, **kwargs)

    def test_branch_rollout_restart_and_stop(self):
        launch = plistlib.loads(self.command('launch-agent', '--tailscale', str(self.ts)).stdout.encode())
        self.assertIn(str(self.db), launch['ProgramArguments'])
        self.assertTrue(launch['RunAtLoad'])
        self.deploy(self.good)
        self.launch()
        ready = self.wait_for(lambda entry: entry['state'] == 'ready')
        self.assertEqual(self.curl(), b'good')
        self.assertEqual(self.curl('/font.woff2'), b'wOF2fixture')
        duplicate = self.command('run', '--tailscale', self.ts, check=False)
        self.assertIn('already running', duplicate.stderr)
        bad = self.commit('bad')
        self.assertNotEqual(self.deploy(self.good, check=False).returncode, 0)
        self.deploy(bad)
        degraded = self.wait_for(lambda entry: entry['state'] == 'degraded')
        self.assertEqual(degraded['target_revision'], bad)
        self.assertEqual(degraded['revision'], self.good)
        self.assertIn('HTTP 503', degraded['problem'])
        self.assertEqual(self.curl(), b'good')

        self.manager.kill()
        self.manager.wait(timeout=5)
        self.wait_closed(ready)
        self.launch()
        restored = self.wait_for(lambda entry: entry['state'] == 'degraded' and entry['pid'] != ready['pid'])
        self.assertEqual(restored['url'], ready['url'])
        snapshots = list((self.root / (self.db.name + '.services')).glob('deploy-*'))
        self.assertEqual(len(snapshots), 1, snapshots)
        self.assertEqual(self.curl(), b'good')
        newer = self.commit('newer')
        self.deploy(newer)
        updated = self.wait_for(lambda entry: entry.get('revision') == newer)
        self.assertEqual(updated['url'], ready['url'])
        self.assertEqual(self.curl(), b'newer')
        self.command('stop', updated['key'])
        self.wait_for(lambda entry: entry['state'] == 'stopped' and self.closed())
        self.wait_closed(updated)

    def register_preview(self):
        worktree = self.repo / '.letthemcook/worktrees/task-104'
        self.git('worktree', 'add', '--detach', str(worktree), self.good)
        with sqlite3.connect(self.db) as conn:
            conn.execute('''INSERT INTO cook_runs(id, project_id, task_id, space, worktree, base,
                hc_session, name, profile, launch_state) VALUES (1, 1, 104, 'fixture', ?, ?, 'fixture',
                'fixture', 'fixture', 'started')''', (str(worktree), self.good))
        self.settings.update(tailnet='fixture.test', https_port=9443 if self.port != 9443 else 9444)
        self.profile.write_text(json.dumps(self.settings))
        self.assertNotEqual(self.command('preview', '1', '104', '2', '--profile', self.profile, check=False).returncode, 0)
        self.command('preview', '1', '104', '1', '--profile', self.profile)

    def test_preview_font_tailscale_stopped_and_acceptance(self):
        self.register_preview()
        self.launch()
        local = self.wait_for(lambda entry: entry['state'] == 'local_only')
        self.assertIn('BackendState=Stopped', local['problem'])
        self.assertIsNone(local['url'])
        self.assertEqual(self.curl('/font.woff2'), b'wOF2fixture')
        self.cli_db('task', 'update', '104', '--status', 'done')
        self.wait_for(lambda entry: not entry['enabled'] and self.closed())
        self.wait_closed(local)
        self.assertNotEqual(self.command('preview', '1', '104', '1', '--profile', self.profile, check=False).returncode, 0)

    def test_launch_agent_and_status_are_read_only(self):
        before = sorted(self.root.iterdir())
        first = self.command('launch-agent', '--tailscale', str(self.ts)).stdout
        second = self.command('launch-agent', '--tailscale', str(self.ts)).stdout
        self.assertEqual(plistlib.loads(first.encode()), plistlib.loads(second.encode()))
        self.assertEqual(self.slots(), [])
        self.assertEqual(sorted(self.root.iterdir()), before)

    def test_accepted_worktree_revision_and_preview_shutdown_are_independent(self):
        self.register_preview()
        worktree = self.repo / '.letthemcook/worktrees/task-104'
        (worktree / 'revision.txt').write_text('reviewed')
        subprocess.run(['git', '-C', str(worktree), 'commit', '-am', 'Accepted preview'], check=True, capture_output=True)
        integrated = subprocess.check_output(['git', '-C', str(worktree), 'rev-parse', 'HEAD'], text=True).strip()
        self.assertNotEqual(integrated, self.good)
        service_profile = self.root / 'branch.json'
        branch_profile = {k: v for k, v in self.settings.items() if k not in ('tailnet', 'https_port')}
        branch_port = free_port()
        service_profile.write_text(json.dumps({**branch_profile, 'port': branch_port}))
        premature = self.command('deploy', '1', 'main', integrated, '--profile', service_profile, check=False)
        self.assertIn('expected the exact integrated revision', premature.stderr)
        self.launch()
        preview = self.wait_for(lambda entry: entry['state'] == 'local_only')
        self.assertEqual(preview['revision'], integrated)
        self.assertEqual(self.curl('/font.woff2'), b'wOF2fixture')

        self.git('merge', '--ff-only', integrated)
        self.cli_db('task', 'update', '104', '--status', 'done')
        self.profile.write_text(service_profile.read_text())
        self.deploy(integrated)
        self.deploy(integrated)

        stopped = self.wait_for(lambda entry: entry['kind'] == 'preview' and entry['state'] == 'stopped')
        self.assertIsNone(stopped['url'])
        self.wait_closed(preview)
        branch = self.wait_for(lambda entry: entry['kind'] == 'branch' and entry['state'] == 'ready')
        self.assertEqual(branch['generation'], 1)
        self.assertEqual(branch['target_revision'], integrated)
        self.assertEqual(branch['revision'], integrated)
        self.assertTrue(worktree.is_dir())
        response = subprocess.check_output(['curl', '--noproxy', '*', '-fsS', '--max-time', '3', branch['url']])
        self.assertEqual(response, b'reviewed')
        self.command('stop', branch['key'])
        self.wait_for(lambda entry: entry['key'] == branch['key'] and entry['state'] == 'stopped')
        self.wait_closed(branch, branch_port)

    def test_pending_withdrawal_requires_manager_receipt(self):
        self.register_preview()
        pending, = self.slots()
        self.assertEqual(pending['state'], 'pending')
        self.command('stop', pending['key'])
        stopping, = self.slots()
        self.assertEqual(stopping['state'], 'stopping')
        self.assertIsNone(stopping['url'])
        self.launch()
        receipt = self.wait_for(lambda entry: entry['state'] == 'stopped')
        self.assertFalse(receipt['enabled'])
        self.assertIsNotNone(receipt['observed_at'])
        self.assertTrue(self.closed())

    def test_preview_stays_local_without_https_capability(self):
        self.register_preview()
        self.ts.write_text(f"""#!{sys.executable}
import json
import sys
assert sys.argv[1:] == ['status', '--json']
print(json.dumps({{
    'BackendState': 'Running',
    'CurrentTailnet': {{'Name': 'fixture.test', 'MagicDNSSuffix': 'test.ts.net', 'MagicDNSEnabled': True}},
    'Self': {{'DNSName': 'fixture.test.ts.net.', 'Online': True}},
    'CertDomains': [],
}}))
""")
        self.launch()
        local = self.wait_for(lambda entry: entry['state'] == 'local_only')
        self.assertIn('HTTPS is not enabled', local['problem'])
        self.assertIsNone(local['url'])
        self.assertEqual(self.curl('/font.woff2'), b'wOF2fixture')
        self.command('stop', local['key'])
        self.wait_for(lambda entry: entry['state'] == 'stopped')
        self.wait_closed(local)

    def test_preview_leaves_foreign_tailnet_route_untouched(self):
        self.register_preview()
        status = {'BackendState': 'Running', 'CertDomains': ['fixture.test.ts.net'],
                  'CurrentTailnet': {'Name': 'fixture.test', 'MagicDNSSuffix': 'test.ts.net', 'MagicDNSEnabled': True},
                  'Self': {'DNSName': 'fixture.test.ts.net.', 'Online': True}}
        config = {'Foreground': {'foreign': {'TCP': {str(self.settings['https_port']): {'HTTPS': True}}}}}
        calls = self.root / 'serve-calls'
        self.ts.write_text(f"""#!{sys.executable}
import json
import sys
from pathlib import Path
if sys.argv[1:] == ['status', '--json']:
    print(json.dumps({status!r}))
elif sys.argv[1:] == ['debug', 'localapi', 'GET', 'serve-config']:
    print(json.dumps({config!r}))
else:
    Path({str(calls)!r}).write_text(repr(sys.argv[1:]))
    sys.exit(1)
""")
        self.launch()
        local = self.wait_for(lambda entry: entry['state'] == 'local_only')
        self.assertIn('already uses port', local['problem'])
        self.command('stop', local['key'])
        self.wait_for(lambda entry: entry['state'] == 'stopped')
        self.wait_closed(local)
        self.assertFalse(calls.exists())

    def test_spa_fallback_does_not_pass_font_readiness(self):
        self.settings['fonts'] = ['/missing-font.woff2']
        self.profile.write_text(json.dumps(self.settings))
        self.deploy(self.good)
        self.launch()
        blocked = self.wait_for(lambda entry: entry['state'] == 'unavailable')
        self.assertIn('HTTP 200 without a recognized web font', blocked['problem'])
        self.assertIsNone(blocked['url'])

    def test_foreign_listener_kept_and_wildcard_rejected(self):
        self.deploy(self.good)
        with closing(socket.socket()) as conflict:
            conflict.bind(('127.0.0.1', self.port))
            conflict.listen()
            self.launch()
            blocked = self.wait_for(lambda entry: entry['state'] == 'unavailable')
            self.assertIn('Address already in use', blocked['problem'])
            self.assertEqual(conflict.getsockname()[1], self.port)
        self.settings['argv'][2] = '0.0.0.0'
        self.profile.write_text(json.dumps(self.settings))
        self.deploy(self.good)
        wildcard = self.wait_for(lambda entry: 'non-loopback listener' in (entry.get('problem') or ''))
        self.assertIsNone(wildcard['url'])
        self.assertNotIn('pid', wildcard)
