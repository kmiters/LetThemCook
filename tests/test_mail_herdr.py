"""Opt-in PTY check with private state and no model calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(BIN))
from ltc_chef_policy import record
from ltc_mail_client import broker_for, storage_path
from ltc_mail_wake import CHEF_NOTICE, COOK_NOTICE, deliver
from ltc_supervisor import supervisor_tab
from ltc_watch import ensure_bound_watcher, schema, watcher_name, watcher_running
from ltc_watch_core import CoreError, get_terminal, send_idle_notice, socket_path


AGENT = r"""
from concurrent.futures import ThreadPoolExecutor
import json, select, subprocess, sys
from pathlib import Path

bin_dir, db, folder, role = map(Path, sys.argv[1:])
role = str(role)
file = folder / (role + '.command')
result = folder / (role + '.result')


def run(args, **options):
    return json.loads(subprocess.check_output(args, text=True, timeout=25, **options))


def mailbox(*args, **options):
    return run([bin_dir / 'ltc-mailbox', '--db', db, *args], **options)


def mcp(name, args):
    request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': name, 'arguments': args}})
    proc = subprocess.run([sys.executable, '-I', bin_dir / 'ltc_chef_tools.py', 'codex',
                           db, 'app', Path.cwd()], input=request + '\n', text=True,
                          stdout=subprocess.PIPE, timeout=10, check=True)
    return json.loads(json.loads(proc.stdout)['result']['content'][0]['text'])


def state(value):
    print(f'\033]7501;state={value}:app=ltc-test\033\\', flush=True)


def reply(value):
    staged = result.with_suffix('.staged-result')
    staged.write_text(json.dumps(value))
    staged.replace(result)


state('idle')
while True:
    if select.select([sys.stdin], [], [], 0.02)[0]:
        notice = input()
        state('working')
        with (folder / (role + '.notices')).open('a') as log:
            print(json.dumps(notice), file=log)
        if role == 'chef':
            while (message := mcp('mail_receive', {})) is not None:
                mcp('mail_acknowledge', {'message_id': message['id'], 'receipt': message['receipt']})
        else:
            while (message := mailbox('receive')) is not None:
                mailbox('acknowledge', message['id'], message['receipt'])
        state('idle')
    if not file.exists():
        continue
    op, *args = json.loads(file.read_text())
    file.unlink()
    if op == 'state':
        state(*args)
        reply(None)
    elif op == 'wait':
        state('working')
        (folder / 'waiting').touch()
        update = run([bin_dir / 'ltc-wait', '--db', db, '--timeout', '20', 'app'])
        state('idle')
        reply(update)
    elif op == 'mcp':
        reply(mcp(*args))
    elif op == 'send_many':
        with ThreadPoolExecutor(max_workers=len(args)) as pool:
            reply(list(pool.map(lambda request: mcp('mail_send', request), args)))
    elif op == 'mail':
        reply(mailbox(*args))
    elif op == 'send':
        target, key, body = args
        reply(mailbox('send', target, key, input=body))
"""


@unittest.skipUnless(os.environ.get('LTC_TEST_HERDR') == '1' and shutil.which('hc') and hasattr(select, 'kqueue'),
                     'requires opt-in isolated macOS Herdr Core')
class HerdrMailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ltc-mail-herdr-', dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / 'registry.sqlite'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('HC_')}
        self.env.update(HC_SESSION='ltc-mail-' + uuid4().hex[:10], XDG_STATE_HOME=tmp.name,
                        XDG_RUNTIME_DIR=tmp.name, XDG_CONFIG_HOME=tmp.name,
                        PATH=tmp.name + os.pathsep + os.environ['PATH'])
        self.addresses = {}
        self.pids = set()
        self.addCleanup(self.stop_test_runtime)
        self.pids.add(self.hc('server', 'status')['pid'])
        self.project = self.root / 'project'
        self.worktree = self.root / 'worktree'
        self.worktree.mkdir()
        self.command('git', 'init', '-q', self.project)
        self.command(BIN / 'ltc-db', '--db', self.db, 'project', 'add', 'app', self.project, '--space', 'test-space')
        self.command(BIN / 'ltc-db', '--db', self.db, 'task', 'add', 'app', 'Synthetic mail')
        agent = self.root / 'agent.py'
        agent.write_text(AGENT)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            schema(conn)
            conn.execute("UPDATE projects SET chef_harness='codex' WHERE id=1")
            token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
            for role, cwd, labels in (
                ('chef', self.project, {'ltc.chef.registry': token, 'ltc.chef.project': '1'}),
                ('cook', self.worktree, {'ltc.registry': token, 'ltc.run': '1', 'ltc.task': '1', 'ltc.project': '1'}),
            ):
                flags = [arg for k, v in (labels | {'herdr.space': 'test-space'}).items()
                         for arg in ('--label', f'{k}={v}')]
                started = self.hc('run', '--bg', '--no-parent', '--no-notify', '--cwd', cwd, *flags,
                                  '--', sys.executable, agent, BIN, self.db, self.root, role)
                self.addresses[role] = started['address']
                terminal = self.hc('get', started['address'])
                self.pids.add(terminal['pid'])
            conn.execute("""INSERT INTO cook_runs(task_id,project_id,space,worktree,base,terminal,
                hc_session,name,profile,launch_state) VALUES(1,1,'test-space',?,'base',?,?,'cook','dev','started')""",
                         (str(self.worktree), self.addresses['cook'], self.env['HC_SESSION']))
        self.name = watcher_name(self.db, 1)
        self.lock = self.root / ('.' + self.name + '.lock')
        bound = self.fixture('chef', 'mcp', 'bind', {})
        self.assertEqual(bound['status'], 'started')
        self.addresses['watcher'] = bound['watcher']['address']
        self.fixture('cook', 'mail', 'peers')
        self.await_value(lambda: watcher_running(self.lock))
        with patch.dict(os.environ, self.env | {'HC_TERMINAL_ID': self.addresses['chef']}, clear=True):
            record(self.db, 1, self.project, 'test-space', 'codex', None)
        self.desktop = self.root / 'herdr-app'
        spaces = {'spaces': [{'id': 'test-space', 'folder': str(self.project), 'tabs': [
            {'id': 'fixture-chef', 'name': supervisor_tab('Chef', 'app'),
             'terminals': [{'terminal': self.addresses['chef']}]}]}]}
        self.desktop.write_text('#!/bin/sh\ncat <<\'EOF\'\n' + json.dumps(spaces) + '\nEOF\n')
        self.desktop.chmod(0o700)

    def command(self, *args):
        return subprocess.run(args, env=self.env, check=True, text=True, capture_output=True, timeout=12).stdout

    def hc(self, *args):
        return json.loads(self.command('hc', *args))

    def await_value(self, condition, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.025)
        self.fail('Isolated Herdr fixture did not reach the expected state')

    def trigger(self, role, *args):
        staged = self.root / (role + '.staged')
        staged.write_text(json.dumps(args))
        staged.replace(self.root / (role + '.command'))

    def result(self, role):
        path = self.root / (role + '.result')
        self.await_value(path.exists)
        result = json.loads(path.read_text())
        path.unlink()
        return result

    def fixture(self, role, *args):
        self.trigger(role, *args)
        return self.result(role)

    def worker(self, parent):
        children = subprocess.run(['/usr/bin/pgrep', '-P', str(parent)], text=True,
                                  capture_output=True, timeout=3).stdout.split()
        if len(children) == 1:
            pid = int(children[0])
            self.pids.add(pid)
            return pid

    def stop_watcher(self):
        address = self.addresses.pop('watcher')
        pid = self.hc('get', address)['pid']
        self.pids.add(pid)
        self.worker(pid)
        self.hc('kill', address)
        self.await_value(lambda: not watcher_running(self.lock))
        self.await_value(lambda: not watcher_running(self.lock.with_suffix('.supervise.lock')))

    def reconcile(self, *, chef_status=0):
        proc = subprocess.run([BIN / 'ltc-chef', '--db', self.db, '--login-recovery', '1.0'],
                              env=self.env, text=True, capture_output=True, timeout=12)
        self.assertEqual(proc.returncode, chef_status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)[0]

    def stop_test_runtime(self):
        with patch.dict(os.environ, self.env, clear=True):
            path = socket_path(self.env['HC_SESSION'])
        if not path.is_socket():
            return
        try:
            status = self.hc('server', 'status')
            self.pids.add(status['pid'])
            self.pids.update(holder['pid'] for holder in status['holders'])
            if 'watcher' in self.addresses:
                watcher = self.hc('get', self.addresses['watcher'])
                if type(watcher.get('pid')) is int:
                    self.worker(watcher['pid'])
            for address in self.addresses.values():
                self.hc('kill', address)
        finally:
            self.hc('server', 'stop')
            self.await_value(lambda: not path.is_socket())
            for pid in self.pids:
                self.await_value(lambda: subprocess.run(
                    ['/bin/ps', '-p', str(pid), '-o', 'pid='], stdout=subprocess.DEVNULL).returncode == 1)

    def test_passive_terminal_exposes_cook_identity_for_done_wake(self):
        self.command('git', '-C', self.project, 'config', 'user.name', 'Fixture')
        self.command('git', '-C', self.project, 'config', 'user.email', 'fixture@example.invalid')
        self.command('git', '-C', self.project, 'commit', '--allow-empty', '-qm', 'base')
        codex = self.root / 'codex'
        codex.write_text('''#!/usr/bin/env python3
import shlex, subprocess, sys, time
from pathlib import Path
prompt = sys.argv[-1]
ack = next(shlex.split(line) for line in prompt.splitlines() if '/ltc-launch-ack --db ' in line)
for _ in range(100):
    if subprocess.run(ack, capture_output=True).returncode == 0: break
    time.sleep(.05)
else: sys.exit(1)
print('›\\n\\nReady · fixture\\n← for agents · ? for shortcuts', flush=True)
print('\\033]7501;state=done:app=codex\\033\\\\', flush=True)
Path(__file__).with_name('passive-wake-notice').write_text(input())
''')
        codex.chmod(0o755)
        task = self.fixture('chef', 'mcp', 'task_add', {'title': 'Passive wake fixture'})['id']
        run = self.fixture('chef', 'mcp', 'dispatch', {'task_id': task, 'profile': 'simple'})
        address = run['herdr']['address']
        self.addresses['passive_cook'] = address
        self.await_value(lambda: (self.hc('get', address).get('status') or {}).get('state') == 'done')
        def harness_foreground():
            current = self.hc('get', address)
            argv = (current.get('foreground') or {}).get('argv') or []
            return current if any(isinstance(a, str) and a.endswith('/codex') for a in argv[:3]) else None
        terminal = self.await_value(harness_foreground)
        foreground = terminal.get('foreground') or {}
        self.assertEqual(foreground.get('pid'), terminal['pid'],
                         {'argv0': (foreground.get('argv') or [None])[0], 'name': foreground.get('name')})
        self.assertTrue(any(Path(part).resolve() == codex.resolve()
                            for part in (foreground.get('argv') or [])[:3]))
        from ltc_mail_done import verified_harness_process
        from ltc_cook_control import get_run
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            registered = get_run(conn, run['run_id'])
            self.assertTrue(verified_harness_process(conn, registered, terminal, 'codex'))
            forged = dict(terminal, foreground=foreground | {'pid': foreground['pid'] + 1})
            self.assertFalse(verified_harness_process(conn, registered, forged, 'codex'))
            # Exec must not leave the launcher's SQLite write lock inherited.
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("UPDATE cook_launches SET request_hash='forged' WHERE run_id=?", (run['run_id'],))
            self.assertFalse(verified_harness_process(conn, registered, terminal, 'codex'))
            conn.rollback()
        self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:' + str(run['run_id']), 'request_key': 'passive-wake',
            'kind': 'information', 'body': 'Synthetic notice payload',
        })
        notice = self.root / 'passive-wake-notice'
        self.await_value(notice.exists)
        self.assertEqual(notice.read_text(), COOK_NOTICE)

    def test_reopen_in_new_space_binds_new_chef_and_completes_successor(self):
        # Both the Core and the project are disposable. The Cook is a deterministic
        # harness substitute; the launch, ACK, report, watcher and MCP are real.
        self.command('git', '-C', self.project, 'config', 'user.name', 'Fixture')
        self.command('git', '-C', self.project, 'config', 'user.email', 'fixture@example.invalid')
        (self.project / 'work.txt').write_text('base\n')
        self.command('git', '-C', self.project, 'add', 'work.txt')
        self.command('git', '-C', self.project, 'commit', '-qm', 'base')
        codex = self.root / 'codex'
        codex.write_text('''#!/usr/bin/env python3
import os, shlex, subprocess, sys, time
from pathlib import Path
prompt = sys.argv[-1]
ack = next(shlex.split(line) for line in prompt.splitlines() if '/ltc-launch-ack --db ' in line)
for attempt in range(100):
    result = subprocess.run(ack, capture_output=True, text=True)
    if result.returncode == 0:
        break
    time.sleep(.05)
else:
    print(result.stderr, file=sys.stderr)
    sys.exit(1)
path = Path('work.txt')
with path.open('a') as out: out.write('resumed\\n' if '# Resumed task' in prompt else 'original\\n')
subprocess.run(['git', 'add', 'work.txt'], check=True)
tree = subprocess.check_output(['git', 'write-tree'], text=True).strip()
report = str(Path(ack[0]).with_name('ltc-report'))
subprocess.run([report, '--db', ack[2], '--outcome', 'fixture complete', '--validation', 'file preserved',
                '--source-tree', tree], check=True)
''')
        codex.chmod(0o755)
        added = self.fixture('chef', 'mcp', 'task_add', {'title': 'Recovery fixture'})
        task = added['id']
        first = self.fixture('chef', 'mcp', 'dispatch', {'task_id': task, 'profile': 'simple'})
        old = first['run_id']
        old_terminal = first['herdr']['address']
        self.addresses['old_cook'] = old_terminal
        self.await_value(lambda: self.hc('get', old_terminal)['state'] == 'finished')
        tree = Path(first['worktree'])
        self.assertEqual((tree / 'work.txt').read_text(), 'base\noriginal\n')
        original_terminal = self.hc('get', old_terminal)
        self.hc('server', 'restart')
        self.pids.add(self.hc('server', 'status')['pid'])
        recovered_terminal = self.hc('get', old_terminal)
        self.assertEqual(recovered_terminal['state'], 'finished')
        self.assertEqual(recovered_terminal['labels'], original_terminal['labels'])
        self.hc('server', 'stop')
        self.hc('server', 'start')
        self.pids.add(self.hc('server', 'status')['pid'])
        recovered_terminal = self.hc('get', old_terminal)
        self.assertEqual(recovered_terminal['state'], 'finished')
        self.assertEqual(recovered_terminal['labels'], original_terminal['labels'])
        self.command(BIN / 'ltc-db', '--db', self.db, 'project', 'update', 'app', '--space', 'new-space')
        agent = self.root / 'agent.py'
        chef = self.hc('run', '--bg', '--no-parent', '--no-notify', '--cwd', self.project,
                       '--label', 'herdr.space=new-space', '--', sys.executable, agent,
                       BIN, self.db, self.root, 'chef2')['address']
        self.addresses['chef2'] = chef
        self.pids.add(self.hc('get', chef)['pid'])
        self.fixture('chef2', 'mcp', 'bind', {})
        page = self.fixture('chef2', 'mcp', 'migration_inspect', {'run_id': old, 'review_page': 0})
        while not page['complete']:
            page = self.fixture('chef2', 'mcp', 'migration_inspect',
                                {'run_id': old, 'review_page': page['next_offset']})
        self.fixture('chef2', 'mcp', 'migration_confirm',
                     {'run_id': old, 'confirm_review': page['fingerprint']})
        successor = self.fixture('chef2', 'mcp', 'resume', {'run_id': old})
        new_terminal = successor['herdr']['address']
        self.addresses['new_cook'] = new_terminal
        self.await_value(lambda: self.hc('get', new_terminal)['state'] == 'finished')
        self.assertEqual((tree / 'work.txt').read_text(), 'base\noriginal\nresumed\n')
        task_view = self.fixture('chef2', 'mcp', 'task_show', {'task_id': task})
        self.assertEqual({report['run_id'] for report in task_view['reports']}, {old, successor['run_id']})
        updates = self.fixture('chef2', 'mcp', 'wait', {'check': True})
        report_runs = {item['run_id'] for item in updates['updates'] if item['ref'].startswith('report:')}
        self.assertTrue({old, successor['run_id']} <= report_runs)
        self.command(BIN / 'ltc-db', '--db', self.db, 'project', 'update', 'app', '--space', 'third-space')
        third_chef = self.hc('run', '--bg', '--no-parent', '--no-notify', '--cwd', self.project,
                             '--label', 'herdr.space=third-space', '--', sys.executable, agent,
                             BIN, self.db, self.root, 'chef3')['address']
        self.addresses['chef3'] = third_chef
        self.pids.add(self.hc('get', third_chef)['pid'])
        self.fixture('chef3', 'mcp', 'bind', {})
        page = self.fixture('chef3', 'mcp', 'migration_inspect', {'run_id': successor['run_id'], 'review_page': 0})
        while not page['complete']:
            page = self.fixture('chef3', 'mcp', 'migration_inspect',
                                {'run_id': successor['run_id'], 'review_page': page['next_offset']})
        self.fixture('chef3', 'mcp', 'migration_confirm',
                     {'run_id': successor['run_id'], 'confirm_review': page['fingerprint']})
        third = self.fixture('chef3', 'mcp', 'resume', {'run_id': successor['run_id']})
        third_terminal = third['herdr']['address']
        self.addresses['third_cook'] = third_terminal
        self.await_value(lambda: self.hc('get', third_terminal)['state'] == 'finished')
        self.assertEqual((tree / 'work.txt').read_text(), 'base\noriginal\nresumed\nresumed\n')
        updates = self.fixture('chef3', 'mcp', 'wait', {'check': True})
        report_runs = {item['run_id'] for item in updates['updates'] if item['ref'].startswith('report:')}
        self.assertTrue({old, successor['run_id'], third['run_id']} <= report_runs)
        latest = self.fixture('chef3', 'mcp', 'task_show', {'task_id': task})
        report = next(item for item in latest['reports'] if item['run_id'] == third['run_id'])
        target = self.command('git', '-C', self.project, 'symbolic-ref', 'HEAD').strip()
        before = self.command('git', '-C', self.project, 'rev-parse', 'HEAD').strip()
        authorized = self.fixture('chef3', 'mcp', 'cook_authorize', {
            'run_id': third['run_id'], 'report_id': report['id'], 'approval': 'Fixture acceptance',
            'source_tree': report['source_tree'], 'target': target, 'target_before': before})
        self.assertEqual(authorized['state'], 'authorized')
        self.command('git', '-C', tree, 'commit', '-qm', 'accepted fixture')
        commit = self.command('git', '-C', tree, 'rev-parse', 'HEAD').strip()
        self.command('git', '-C', self.project, 'merge', '--ff-only', commit)
        (tree / 'untracked-result').write_text('keep this evidence')
        (self.root / 'fixture-excludes').write_text('local-cache/\n')
        self.command('git', '-C', self.project, 'config', 'core.excludesFile', self.root / 'fixture-excludes')
        (tree / 'local-cache').mkdir()
        (tree / 'local-cache' / 'evidence').write_text('keep this cache')
        self.fixture('chef3', 'mcp', 'task_update', {'task_id': task, 'status': 'done'})
        finalized = self.fixture('chef3', 'mcp', 'cook_finalize',
                                 {'run_id': third['run_id'], 'source_commit': commit, 'target_after': commit})
        self.assertEqual(finalized['state'], 'completed')
        self.assertIsNotNone(finalized['retained_at'])
        self.assertEqual((self.project / 'work.txt').read_text(), 'base\noriginal\nresumed\nresumed\n')
        self.assertTrue(tree.exists())
        self.assertEqual((tree / 'work.txt').read_text(), 'base\noriginal\nresumed\nresumed\n')
        self.assertEqual((tree / 'untracked-result').read_text(), 'keep this evidence')
        self.assertEqual((tree / 'local-cache' / 'evidence').read_text(), 'keep this cache')
        for name in ('old_cook', 'new_cook', 'third_cook'):
            self.assertEqual(self.hc('get', self.addresses[name])['state'], 'finished')
        cleanup = subprocess.run([BIN / 'ltc-cook-control', '--db', self.db, 'cleanup', str(third['run_id'])],
                                 env=self.env, text=True, capture_output=True, timeout=12)
        self.assertNotEqual(cleanup.returncode, 0)
        self.assertEqual(json.loads(cleanup.stdout)['state'], 'refused')
        self.assertTrue(tree.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            from ltc_cook_control import get_run, verify_cleanup
            with self.assertRaisesRegex(ValueError, 'Migrated worktree is retained'):
                verify_cleanup(conn, get_run(conn, third['run_id']), str(self.project), discard=False)
            edges = conn.execute('SELECT old_space,new_space FROM cook_space_migrations ORDER BY successor')
            self.assertEqual([tuple(row) for row in edges],
                             [('test-space', 'new-space'), ('new-space', 'third-space')])

    def test_new_boss_recovers_cook_after_installation_space_changes(self):
        installation = self.root / 'installation'
        installation.mkdir()
        shutil.copytree(BIN, installation / 'bin', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copytree(ROOT / 'prompts', installation / 'prompts')
        shutil.copy2(ROOT / 'config.json', installation / 'config.json')
        self.command('git', 'init', '-q', installation)
        self.command('git', '-C', installation, 'config', 'user.name', 'Fixture')
        self.command('git', '-C', installation, 'config', 'user.email', 'fixture@example.invalid')
        (installation / 'result.txt').write_text('base\n')
        self.command('git', '-C', installation, 'add', '.')
        self.command('git', '-C', installation, 'commit', '-qm', 'base')
        self.command(BIN / 'ltc-db', '--db', self.db, 'project', 'add', 'installation', installation,
                     '--space', 'boss-old')
        agent = self.root / 'boss-agent.py'
        agent.write_text(AGENT.replace("db, 'app', Path.cwd()", "db, 'installation', Path.cwd()"))
        codex = self.root / 'codex'
        codex.write_text('''#!/usr/bin/env python3
import shlex, subprocess, sys, time
from pathlib import Path
prompt = sys.argv[-1]
ack = next(shlex.split(line) for line in prompt.splitlines() if '/ltc-launch-ack --db ' in line)
for attempt in range(100):
    result = subprocess.run(ack, capture_output=True, text=True)
    if result.returncode == 0: break
    time.sleep(.05)
else: sys.exit(1)
with Path('result.txt').open('a') as out:
    out.write('resumed\\n' if '# Resumed task' in prompt else 'original\\n')
report = str(Path(ack[0]).with_name('ltc-report'))
subprocess.run([report, '--db', ack[2], '--outcome', 'boss fixture complete',
                '--validation', 'result preserved'], check=True)
''')
        codex.chmod(0o755)
        def start_boss(role, space):
            address = self.hc('run', '--bg', '--no-parent', '--no-notify', '--cwd', installation,
                              '--label', 'herdr.space=' + space, '--', sys.executable, agent,
                              installation / 'bin', self.db, self.root, role)['address']
            self.addresses[role] = address
            self.pids.add(self.hc('get', address)['pid'])
            bound = self.fixture(role, 'mcp', 'bind', {})
            if bound['status'] == 'started':
                self.addresses[role + '-watcher'] = bound['watcher']['address']
            return address

        start_boss('boss-old', 'boss-old')
        task = self.fixture('boss-old', 'mcp', 'task_add', {'title': 'Boss recovery'})['id']
        first = self.fixture('boss-old', 'mcp', 'dispatch', {'task_id': task, 'profile': 'simple'})
        self.addresses['boss-old-cook'] = first['herdr']['address']
        self.await_value(lambda: self.hc('get', self.addresses['boss-old-cook'])['state'] == 'finished')
        self.command(BIN / 'ltc-db', '--db', self.db, 'project', 'update', 'installation', '--space', 'boss-new')
        start_boss('boss-new', 'boss-new')
        self.fixture('boss-new', 'mcp', 'mail_peers', {})
        page = self.fixture('boss-new', 'mcp', 'migration_inspect', {'run_id': first['run_id'], 'review_page': 0})
        while not page['complete']:
            page = self.fixture('boss-new', 'mcp', 'migration_inspect',
                                {'run_id': first['run_id'], 'review_page': page['next_offset']})
        self.fixture('boss-new', 'mcp', 'migration_confirm',
                     {'run_id': first['run_id'], 'confirm_review': page['fingerprint']})
        resumed = self.fixture('boss-new', 'mcp', 'resume', {'run_id': first['run_id']})
        self.addresses['boss-new-cook'] = resumed['herdr']['address']
        self.await_value(lambda: self.hc('get', self.addresses['boss-new-cook'])['state'] == 'finished')
        self.assertEqual((Path(first['worktree']) / 'result.txt').read_text(), 'base\noriginal\nresumed\n')
        task_view = self.fixture('boss-new', 'mcp', 'task_show', {'task_id': task})
        self.assertEqual({row['run_id'] for row in task_view['reports']}, {first['run_id'], resumed['run_id']})

    def test_active_wait_and_idle_wake_after_watcher_restart(self):
        self.trigger('chef', 'wait')
        self.await_value(lambda: (self.root / 'waiting').exists())
        sent = self.fixture('cook', 'send', 'chef:1', 'active', 'Private fixture body')
        update = self.result('chef')
        self.assertTrue(update['mail_pending'])
        self.assertFalse((self.root / 'chef.notices').exists())
        message = self.fixture('chef', 'mcp', 'mail_receive', {})
        self.assertEqual(message['id'], sent['id'])
        self.fixture('chef', 'mcp', 'mail_acknowledge', {'message_id': message['id'], 'receipt': message['receipt']})

        self.fixture('cook', 'state', 'done')
        messages = [self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:1', 'request_key': f'part-{i}', 'kind': 'information', 'body': f'Private part {i}',
        }) for i in range(3)]
        with self.assertRaises(subprocess.CalledProcessError) as refusal:
            self.hc('send', '--if', 'idle', self.addresses['cook'], COOK_NOTICE)
        self.assertEqual(json.loads(refusal.exception.stderr)['error']['kind'], 'status_mismatch')
        self.assertFalse((self.root / 'cook.notices').exists())
        supervisor = self.hc('get', self.addresses['watcher'])['pid']
        self.pids.add(supervisor)
        worker = self.await_value(lambda: self.worker(supervisor))
        self.hc('label', self.addresses['cook'], 'ltc.project=foreign')
        self.fixture('cook', 'state', 'idle')
        os.kill(worker, signal.SIGTERM)
        self.await_value(lambda: self.worker(supervisor) not in (worker, None) and watcher_running(self.lock))
        self.assertFalse((self.root / 'cook.notices').exists())
        self.hc('kill', self.addresses.pop('watcher'))
        self.await_value(lambda: not watcher_running(self.lock))
        self.hc('label', self.addresses['cook'], 'ltc.project=1')
        retry = self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:1', 'request_key': 'part-2', 'kind': 'information', 'body': 'Private part 2',
        })
        self.assertEqual(retry, messages[-1])
        restarted = self.hc('get', self.name)
        self.addresses['watcher'] = restarted['address']
        self.pids.add(restarted['pid'])
        self.await_value(lambda: self.worker(restarted['pid']))
        for item in messages:
            self.await_value(lambda: self.fixture('chef', 'mcp', 'mail_status',
                                                  {'message_id': item['id']})['state'] == 'acknowledged')
        self.await_value(lambda: self.hc('get', self.addresses['cook'])['turn'] == 1)
        self.assertEqual((self.root / 'cook.notices').read_text().splitlines(), [json.dumps(COOK_NOTICE)])

        # A fresh commit reaches an idle Chef through the running watcher.
        sent = self.fixture('cook', 'send', 'chef:1', 'idle', 'Another private fixture body')
        self.await_value(lambda: self.fixture('cook', 'mail', 'status', sent['id'])['state'] == 'acknowledged')
        # The active wait above plus one new prompt.
        self.await_value(lambda: self.hc('get', self.addresses['chef'])['turn'] == 2)
        self.assertEqual((self.root / 'chef.notices').read_text().splitlines(), [json.dumps(CHEF_NOTICE)])

    def acknowledged(self, message_id):
        status = self.fixture('chef', 'mcp', 'mail_status', {'message_id': message_id})
        if status['state'] == 'acknowledged':
            return status

    def test_reconciliation_reports_live_legacy_worker(self):
        self.stop_watcher()
        token = self.hc('get', self.addresses['chef'])['labels']['ltc.chef.registry']
        legacy = self.hc('run', '--bg', '--no-parent', '--no-notify', '--name', self.name,
                         '--label', f'ltc.watch.registry={token}', '--label', 'ltc.watch.project=1',
                         '--cwd', self.project, '--', sys.executable, BIN / 'ltc_watch.py', '--db', self.db,
                         'run', 'app')
        self.addresses['watcher'] = legacy['address']
        self.pids.add(self.hc('get', legacy['address'])['pid'])
        self.await_value(lambda: watcher_running(self.lock))
        result = self.reconcile()
        self.assertEqual(result['watcher'], 'blocked')
        self.assertIn('Legacy watcher ' + legacy['address'], result['watcher_error'])
        self.assertEqual(self.hc('get', self.name)['address'], legacy['address'])
        replacement = self.fixture('chef', 'mcp', 'bind', {})
        self.assertEqual((replacement['status'], replacement['replaced']), ('started', legacy['address']))
        self.assertNotEqual(replacement['watcher']['address'], legacy['address'])
        self.addresses['watcher'] = replacement['watcher']['address']
        self.await_value(lambda: watcher_running(self.lock))
        self.stop_watcher()

        # A renamed Chef tab can block login resume independently of its watcher.
        self.desktop.write_text(self.desktop.read_text().replace(
            json.dumps(supervisor_tab('Chef', 'app')), '"Renamed terminal"'))
        result = self.reconcile(chef_status=1)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['watcher'], 'started')
        self.addresses['watcher'] = self.hc('get', self.name)['address']

    def test_state_change_refuses_input_and_recovers_after_storage_refusal(self):
        self.fixture('cook', 'state', 'done')
        message = self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:1', 'request_key': 'race', 'kind': 'information', 'body': 'Private fixture',
        })
        self.stop_watcher()
        self.fixture('cook', 'state', 'idle')
        token = self.hc('get', self.addresses['cook'])['labels']['ltc.registry']

        def race(session, address, notice):
            self.fixture('cook', 'state', 'working')
            self.await_value(lambda: self.hc('get', self.addresses['cook'])['status']['state'] == 'working')
            try:
                send_idle_notice(session, address, notice)
            except CoreError as error:
                self.assertEqual(error.kind, 'status_mismatch')
                raise
            self.fail('Herdr accepted the input after the Cook became working')

        with patch.dict(os.environ, self.env, clear=True), closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            broker = broker_for(self.db)
            deliver(conn, broker, 1, token, self.fail, clock=lambda: 100,
                    get_terminal=get_terminal, send_notice=race)
            self.assertEqual(broker.wake_batches(1, token, 114), [])
            self.assertEqual(len(broker.wake_batches(1, token, 115)), 1)
        self.assertFalse((self.root / 'cook.notices').exists())
        self.fixture('cook', 'state', 'idle')

        storage = storage_path(self.db)
        storage.chmod(0o755)
        try:
            self.assertEqual(self.reconcile()['watcher'], 'started')
            self.addresses['watcher'] = self.hc('get', self.name)['address']
            self.await_value(lambda: 'mail wake unavailable' in self.command('hc', 'read', self.addresses['watcher']))
            self.assertFalse((self.root / 'cook.notices').exists())
        finally:
            storage.chmod(0o700)
        self.stop_watcher()
        self.assertEqual(self.reconcile()['watcher'], 'started')
        self.addresses['watcher'] = self.hc('get', self.name)['address']
        self.assertEqual(self.await_value(lambda: self.acknowledged(message['id']))['attempts'], 1)
        self.assertEqual((self.root / 'cook.notices').read_text().splitlines(), [json.dumps(COOK_NOTICE)])

    def test_recovery_and_worker_leave_absent_core_stopped(self):
        self.fixture('cook', 'state', 'done')
        message = self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:1', 'request_key': 'outage', 'kind': 'information', 'body': 'Private fixture',
        })
        self.stop_test_runtime()
        self.addresses.clear()

        with patch.dict(os.environ, self.env, clear=True):
            path = socket_path(self.env['HC_SESSION'])
            with self.assertRaises(OSError):
                ensure_bound_watcher(self.db, 1)
        self.assertFalse(path.exists())
        result = self.reconcile()
        self.assertEqual(result['watcher'], 'blocked')
        self.assertIn('No listening Herdr Core socket', result['watcher_error'])
        self.assertFalse(path.exists())

        def observed_absence():
            with closing(sqlite3.connect(self.db)) as conn:
                return conn.execute("SELECT 1 FROM watch_observations WHERE run_id=1 AND state=?",
                                    ('unknown:herdr_unavailable_or_terminal_missing',)).fetchone()

        with subprocess.Popen([BIN / 'ltc-watch', '--db', self.db, 'run', 'app', '--interval', '1'],
                              env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as worker:
            try:
                self.await_value(observed_absence)
                self.assertFalse(path.exists())
            finally:
                worker.terminate()
                worker.wait(timeout=5)
        with closing(sqlite3.connect(storage_path(self.db) / 'messages.sqlite')) as conn:
            self.assertEqual(conn.execute('SELECT attempts, acknowledged_at FROM messages WHERE id=?',
                                          (message['id'],)).fetchone(), (0, None))


    def test_task124_concurrent_watcher_recovery(self):
        self.trigger('chef', 'wait')
        self.await_value(lambda: (self.root / 'waiting').exists())
        sent = self.fixture('cook', 'send', 'chef:1', 'active', 'Private fixture body')
        update = self.result('chef')
        self.assertTrue(update['mail_pending'])
        self.assertFalse((self.root / 'chef.notices').exists())
        message = self.fixture('chef', 'mcp', 'mail_receive', {})
        self.assertEqual(message['id'], sent['id'])
        self.fixture('chef', 'mcp', 'mail_acknowledge', {'message_id': message['id'], 'receipt': message['receipt']})

        self.fixture('cook', 'state', 'done')
        messages = self.fixture('chef', 'send_many', *[{
            'recipient': 'cook:1', 'request_key': f'part-{i}', 'kind': 'information', 'body': f'Private part {i}',
        } for i in range(3)])
        with self.assertRaises(subprocess.CalledProcessError) as refusal:
            self.hc('send', '--if', 'idle', self.addresses['cook'], COOK_NOTICE)
        self.assertEqual(json.loads(refusal.exception.stderr)['error']['kind'], 'status_mismatch')
        self.assertFalse((self.root / 'cook.notices').exists())
        supervisor = self.hc('get', self.addresses['watcher'])['pid']
        self.pids.add(supervisor)
        worker = self.await_value(lambda: self.worker(supervisor))
        self.hc('label', self.addresses['cook'], 'ltc.project=foreign')
        self.fixture('cook', 'state', 'idle')
        os.kill(worker, signal.SIGTERM)
        self.await_value(lambda: self.worker(supervisor) not in (worker, None) and watcher_running(self.lock))
        self.assertFalse((self.root / 'cook.notices').exists())
        self.stop_watcher()
        self.hc('label', self.addresses['cook'], 'ltc.project=1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            states = list(pool.map(lambda _: self.reconcile()['watcher'], range(2)))
        self.assertCountEqual(states, ['started', 'already_running'])
        restarted = self.hc('get', self.name)
        self.addresses['watcher'] = restarted['address']
        self.pids.add(restarted['pid'])
        self.await_value(lambda: self.worker(restarted['pid']))
        for item in messages:
            status = self.await_value(lambda: self.acknowledged(item['id']))
            self.assertEqual(status['attempts'], 1)
        self.await_value(lambda: self.hc('get', self.addresses['cook'])['turn'] == 1)
        self.assertEqual((self.root / 'cook.notices').read_text().splitlines(), [json.dumps(COOK_NOTICE)])

        # A fresh commit reaches an idle Chef through the running watcher.
        sent = self.fixture('cook', 'send', 'chef:1', 'idle', 'Another private fixture body')
        self.await_value(lambda: self.fixture('cook', 'mail', 'status', sent['id'])['state'] == 'acknowledged')
        # The active wait above plus one new prompt.
        self.await_value(lambda: self.hc('get', self.addresses['chef'])['turn'] == 2)
        self.assertEqual((self.root / 'chef.notices').read_text().splitlines(), [json.dumps(CHEF_NOTICE)])
