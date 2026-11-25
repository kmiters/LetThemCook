"""Exercise login jobs and native resume without changing the real GUI domain."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import plistlib
import socketserver
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import ltc_login

NATIVE = '619b8d99-b05b-4b04-9740-927fff06c91d'


def reply(argv, code=0, output='', error=''):
    return subprocess.CompletedProcess(argv, code, output, error)


class LoginJobTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='ltc-104-login-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.db = self.home / 'registry.sqlite'
        with closing(sqlite3.connect(self.db)):
            pass
        self.domain = f'gui/{os.getuid()}'
        self.app = self.home / 'Applications/Herdr Desktop.app'
        (self.app / 'Contents').mkdir(parents=True)
        (self.app / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier': 'dev.herdr.app'}))
        self.jobs = {}
        self.calls = []
        self.fail = None

    def launchctl(self, argv):
        self.calls.append(argv[1:])
        _, action, target, *extra = argv
        if action == 'print' and target == self.domain:
            return reply(argv)
        label = target.removeprefix(self.domain + '/')
        if action == 'print':
            if label not in self.jobs:
                return reply(argv, 113, error=f'Could not find service "{label}"')
            path, spec = self.jobs[label]
            args = '\n'.join('\t\t' + arg for arg in spec['ProgramArguments'])
            return reply(argv, output=f'\tpath = {path}\n\targuments = {{\n{args}\n\t}}\n')
        self.assertEqual((action, target), ('bootstrap', self.domain))
        path = Path(extra[0])
        self.assertTrue(path.is_file())
        spec = plistlib.loads(path.read_bytes())
        if self.fail == spec['Label']:
            return reply(argv, 5, error='fixture failure')
        self.jobs[spec['Label']] = (path, spec)
        return reply(argv)

    def install(self):
        with (patch('ltc_login.Path.home', return_value=self.home),
              patch('ltc_login.sys.platform', 'darwin'),
              patch('ltc_login.command', side_effect=self.launchctl)):
            return ltc_login.install(self.db, self.app)

    @unittest.skipIf(os.getuid() == 0, 'LaunchAgent installation is for a non-root account')
    def test_validated_install_idempotence_and_partial_retry(self):
        service, chef = ltc_login.labels(self.db)
        self.fail = chef
        with self.assertRaisesRegex(ValueError, 'fixture failure'):
            self.install()
        self.assertIn(service, self.jobs)
        self.assertNotIn(chef, self.jobs)
        self.fail = None
        results = self.install()
        self.assertEqual([job['state'] for job in results], ['loaded', 'loaded'])
        with patch.dict(os.environ, {'PATH': os.environ['PATH'] + ':/different-onboarding-shell'}):
            self.assertEqual(self.install(), results)
        self.assertEqual(sum(call[0] == 'bootstrap' for call in self.calls), 3)
        self.assertTrue(self.jobs[service][1]['KeepAlive'])
        self.assertIn('ltc-services', self.jobs[service][1]['ProgramArguments'][1])
        self.assertEqual(self.jobs[chef][1]['StartInterval'], 30)
        self.assertIn('ltc-login', self.jobs[chef][1]['ProgramArguments'][1])
        self.assertEqual(self.jobs[chef][1]['ProgramArguments'][-1], str(self.app))

    @unittest.skipIf(os.getuid() == 0, 'LaunchAgent installation is for a non-root account')
    def test_foreign_job_is_not_changed(self):
        service, chef = ltc_login.labels(self.db)
        self.jobs[chef] = (self.home / 'elsewhere.plist', {'ProgramArguments': ['foreign']})
        with self.assertRaisesRegex(ValueError, 'identity differs'):
            self.install()
        self.assertEqual(set(self.jobs), {chef})
        self.assertFalse((self.home / 'Library/LaunchAgents').exists())

    def test_waits_for_desktop_opens_once_per_boot_and_keeps_diagnostics(self):
        calls = []
        ready = False

        def desktop(argv, **kwargs):
            calls.append(tuple(argv))
            if argv[:2] == ['herdr-app', 'ls']:
                return reply(argv, 0 if ready else 1)
            if argv[0] == '/usr/bin/open':
                self.assertEqual(argv[-1], str(self.app))
                return reply(argv)
            self.assertEqual(argv[-2:], ['--login-recovery', '2.0'])
            self.assertNotIn('HC_TERMINAL_ID', kwargs['env'])
            self.assertNotIn('HC_SOCKET', kwargs['env'])
            return reply(argv, output='[{"project":"Boss","status":"already_present","detail":"private",'
                                      '"warnings":["Space folder differs"],"watcher":"blocked",'
                                      '"watcher_error":"Legacy watcher needs replacement"}]')

        with (patch('ltc_login.boot_id', return_value='2.0'),
              patch('ltc_login.command', side_effect=desktop),
              patch.dict(os.environ, {'HC_SOCKET': 'fixture', 'HC_TERMINAL_ID': 'fixture'})):
            self.assertEqual(ltc_login.tick(self.db, self.app), {'state': 'waiting_for_herdr'})
            self.assertEqual(ltc_login.tick(self.db, self.app), {'state': 'waiting_for_herdr'})
            ready = True
            result = ltc_login.tick(self.db, self.app)
        self.assertEqual(sum(argv[0] == '/usr/bin/open' for argv in calls), 1)
        self.assertEqual(result['projects'], [{'project': 'Boss', 'status': 'already_present',
                                               'warnings': ['Space folder differs'], 'watcher': 'blocked',
                                               'watcher_error': 'Legacy watcher needs replacement'}])
        ltc_login.record_status(self.db, result)
        self.assertEqual(ltc_login.recovery_status(self.db)['state'], 'reconciled')
        self.assertEqual(ltc_login.recovery_status(self.db)['projects'], result['projects'])

    def test_does_not_reopen_desktop_after_observing_it_ready(self):
        responses = [reply([]), reply([], output='[]'), reply([], 1)]
        with (patch('ltc_login.boot_id', return_value='2.0'),
              patch('ltc_login.command', side_effect=responses) as calls):
            self.assertEqual(ltc_login.tick(self.db, self.app)['state'], 'reconciled')
            self.assertEqual(ltc_login.tick(self.db, self.app)['state'], 'waiting_for_herdr')
        self.assertEqual(calls.call_count, 3)
        self.assertNotIn('/usr/bin/open', [call.args[0][0] for call in calls.call_args_list])


class ChefResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='ltc-104-chef-', dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / 'registry.sqlite'
        self.project = self.root / 'project'
        self.project.mkdir()
        subprocess.run(['git', 'init', '-q', self.project], check=True)
        subprocess.run([ROOT / 'bin/ltc-db', '--db', self.db, 'project', 'add', 'fixture',
                        self.project, '--space', 'sp1'], check=True, capture_output=True)
        self.scope = {'id': 1, 'space': 'sp1', 'path': str(self.project), 'chef_harness': 'codex'}
        self.space = {'id': 'sp1', 'folder': str(self.project), 'tabs': []}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute('''CREATE TABLE chef_policy_receipts (
                project_id INTEGER, space TEXT, hc_session TEXT, terminal TEXT, created_ms INTEGER,
                root TEXT, harness TEXT, version INTEGER)''')
            conn.execute('INSERT INTO chef_policy_receipts VALUES (1,?,?,?,?,?,?,?)',
                         ('sp1', 'default', 'old-chef', 42, str(self.project), 'codex', ltc_login.VERSION))
            with patch.dict(os.environ, {'HC_TERMINAL_ID': 'old-chef', 'HC_SESSION': 'default', 'HC_SOCKET': ''}):
                with patch('ltc_login.terminal_birth', return_value=41):
                    ltc_login.record_session(conn, 1, self.project, NATIVE)
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='chef_login_sessions'").fetchone())
                with patch('ltc_login.terminal_birth', return_value=42):
                    ltc_login.record_session(conn, 1, self.project, NATIVE)

    def test_verified_absence_claimed_once_and_occupied_space_preserved(self):
        with patch.dict(os.environ, {'HC_SESSION': 'default'}):
            with patch('ltc_watch_core.get_terminal', return_value={'state': 'live'}):
                with self.assertRaisesRegex(ValueError, 'not verified absent'):
                    ltc_login.resume_at_login(self.db, self.scope, self.space, '1.0')
            with patch('ltc_watch_core.get_terminal', return_value=None):
                self.assertEqual(ltc_login.resume_at_login(self.db, self.scope, self.space, '1.0'), NATIVE)
                with self.assertRaisesRegex(ValueError, 'attempted this boot'):
                    ltc_login.resume_at_login(self.db, self.scope, self.space, '1.0')
                for name in ('Chef @ other', 'Boss @ Let Them Cook', '🙆 Boss @ other'):
                    with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Another Boss or Chef tab'):
                        ltc_login.resume_at_login(self.db, self.scope, dict(self.space, tabs=[{'name': name}]), '2.0')
                self.assertEqual(ltc_login.resume_at_login(self.db, self.scope, self.space, '2.0'), NATIVE)

    def launcher_fixture(self):
        desktop = self.root / 'herdr-app'
        desktop.write_text('#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\n'
                           'if sys.argv[1] == "ls": print(os.environ["FIXTURE_SPACE"])\n'
                           'else:\n'
                           ' Path(os.environ["FIXTURE_ARGS"]).write_text(json.dumps(sys.argv[1:]))\n'
                           ' print("{}")\n')
        desktop.chmod(0o700)
        hc = self.root / 'hc'
        hc.write_text('#!/bin/sh\nexit 97\n')
        hc.chmod(0o700)
        args = self.root / 'tab-args.json'
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'], HC_SESSION='default',
                   XDG_RUNTIME_DIR=str(self.root), XDG_CONFIG_HOME=str(self.root),
                   FIXTURE_ARGS=str(args),
                   FIXTURE_SPACE=json.dumps({'spaces': [dict(self.space, folder=str(self.root))]}))
        env.pop('HC_SOCKET', None)
        return env, args

    @contextmanager
    def core_terminal(self, terminal=None):
        class CoreLookup(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                response = {'jsonrpc': '2.0', 'id': request['id']}
                if request['method'] != 'terminal.get' or request['params'] != {'terminal': 'old-chef'}:
                    response['error'] = {'data': {'kind': 'invalid_request'}}
                elif terminal is None:
                    response['error'] = {'data': {'kind': 'not_found'}}
                else:
                    response['result'] = terminal
                self.wfile.write(json.dumps(response).encode() + b'\n')

        runtime = self.root / 'herdr-core'
        runtime.mkdir(exist_ok=True)
        socket = runtime / 'default.sock'
        with socketserver.UnixStreamServer(str(socket), CoreLookup) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()
                socket.unlink()

    def test_launcher_resumes_exact_native_id_through_existing_policy(self):
        env, args = self.launcher_fixture()
        cmd = [ROOT / 'bin/ltc-chef', '--db', self.db, '--login-recovery', '5.0']
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE chef_policy_receipts SET version=?', (ltc_login.PRE_USER_RULES_VERSION,))
        with self.core_terminal():
            launch = subprocess.run(cmd, capture_output=True, text=True, env=env, check=True, timeout=10)
        result = json.loads(launch.stdout)[0]
        self.assertEqual(result['status'], 'started')
        self.assertEqual(result['warnings'], ['Herdr Space saved folder differs from the registered Chef checkout'])
        tab = json.loads(args.read_text())
        self.assertEqual(tab[:2], ['do', 'tab.new'])
        self.assertEqual(tab[tab.index('--space') + 1], 'sp1')
        self.assertEqual(tab[tab.index('--folder') + 1], str(self.project))
        self.assertEqual(tab[tab.index('--focus') + 1], 'false')
        native = json.loads(tab[tab.index('--argv') + 1])
        self.assertIn('--ltc-policy', native)
        self.assertEqual(native[native.index('resume') + 1], NATIVE)
        self.assertEqual(native[-1].count((ROOT / 'prompts/user-rules.md').read_text().strip()), 1)
        args.unlink()
        repeat = subprocess.run(cmd, capture_output=True, text=True, env=env)
        self.assertIn('attempted this boot', json.loads(repeat.stdout)[0]['error'])
        self.assertFalse(args.exists())

        env['FIXTURE_SPACE'] = json.dumps({'spaces': [dict(
            self.space, folder=str(self.root), tabs=[{'id': 'existing', 'name': 'Chef @ fixture'}]
        )]})
        observed = subprocess.run([*cmd[:-1], '6.0'], capture_output=True, text=True, env=env, check=True)
        existing = json.loads(observed.stdout)[0]
        self.assertEqual(existing['status'], 'migration_required')
        self.assertEqual(existing['tabs'], ['existing'])
        self.assertEqual(existing['warnings'], result['warnings'])
        self.assertFalse(args.exists())

    def test_launcher_preserves_existing_boss_tabs_and_checks_identity(self):
        env, args = self.launcher_fixture()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE projects SET name=?,path=? WHERE id=1', ('LetThemCook', str(ROOT)))
            conn.execute('UPDATE chef_policy_receipts SET root=? WHERE project_id=1', (str(ROOT),))
            conn.execute('UPDATE chef_login_sessions SET checkout=? WHERE project=1', (str(ROOT),))
        cmd = [ROOT / 'bin/ltc-boss', '--db', self.db, '--login-recovery', '5.0']
        terminal = {'address': 'old-chef', 'state': 'live', 'cwd': str(ROOT), 'created_ms': 42}
        tab = {'id': 'boss-tab', 'terminals': [{'terminal': 'old-chef'}]}
        canonical = dict(tab, name='Boss @ Let Them Cook')
        decorated = dict(tab, name='🙆 Boss @ Let Them Cook')
        reused_terminal = dict(terminal, created_ms=43)
        duplicate = dict(canonical, id='another-boss-tab', terminals=[{'terminal': 'another-chef'}])
        cases = (
            ([canonical], terminal, 'already_present', 0),
            ([decorated], terminal, 'already_present', 0),
            ([decorated], reused_terminal, 'migration_required', 0),
            ([decorated, duplicate], terminal, 'migration_required', 0),
            ([dict(decorated, name='🙆 Boss @ other')], terminal, 'error', 1),
        )
        for tabs, reported_terminal, status, exit_code in cases:
            with self.subTest(tabs=tabs, birth=reported_terminal['created_ms']):
                fixture = dict(self.space, folder=str(ROOT), tabs=tabs)
                with self.core_terminal(reported_terminal):
                    result = subprocess.run(cmd, text=True, capture_output=True, timeout=10, env=dict(
                        env, FIXTURE_SPACE=json.dumps({'spaces': [fixture]})))
                self.assertEqual(result.returncode, exit_code, result.stderr)
                report, = json.loads(result.stdout)
                self.assertEqual(report['status'], status)
                if exit_code:
                    self.assertIn('Another Boss or Chef tab', report['error'])
                else:
                    self.assertEqual(report['tabs'], [item['id'] for item in tabs])
                self.assertFalse(args.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT state FROM chef_login_attempts').fetchall(), [('observed',)])

    def test_concurrent_launchers_request_recovery_once(self):
        env, args = self.launcher_fixture()
        cmd = [ROOT / 'bin/ltc-chef', '--db', self.db, '--login-recovery', '5.0']

        def launch():
            return subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=10)

        with self.core_terminal(), ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(launch) for _ in range(2)]
            outcomes = [attempt.result() for attempt in attempts]
        self.assertCountEqual([result.returncode for result in outcomes], [0, 1])
        reports = [json.loads(result.stdout)[0] for result in outcomes]
        self.assertCountEqual([report['status'] for report in reports], ['started', 'error'])
        rejected = next(report for report in reports if report['status'] == 'error')
        self.assertIn('attempted this boot', rejected['error'])
        self.assertEqual(json.loads(args.read_text())[:2], ['do', 'tab.new'])

    def test_mismatched_folder_does_not_relax_recovery_evidence(self):
        space = dict(self.space, folder=str(self.root))
        with patch.dict(os.environ, {'HC_SESSION': 'default', 'HC_SOCKET': ''}):
            with patch('ltc_watch_core.get_terminal') as herdr:
                for changed in (dict(space, id='other'), dict(space, machine='remote')):
                    with self.assertRaisesRegex(ValueError, 'pinned local Chef Space'):
                        ltc_login.resume_at_login(self.db, self.scope, changed, '1.0')
                with self.assertRaisesRegex(ValueError, 'checkout, harness or session'):
                    ltc_login.resume_at_login(self.db, dict(self.scope, path=str(self.root)), space, '1.0')
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('UPDATE chef_policy_receipts SET created_ms=41')
                with self.assertRaisesRegex(ValueError, 'No matching policy receipt'):
                    ltc_login.resume_at_login(self.db, self.scope, space, '1.0')
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('DELETE FROM chef_login_sessions')
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM chef_login_attempts').fetchone()[0], 0)
                with self.assertRaisesRegex(ValueError, 'No verified native'):
                    ltc_login.resume_at_login(self.db, self.scope, space, '1.0')
                herdr.assert_not_called()
