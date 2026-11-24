"""Opt-in PTY check with private state and no model calls."""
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

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(BIN))
from ltc_mail_wake import CHEF_NOTICE, COOK_NOTICE
from ltc_watch import schema, watcher_name, watcher_running


AGENT = r"""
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

    def stop_test_runtime(self):
        try:
            status = self.hc('server', 'status')
            self.pids.add(status['pid'])
            self.pids.update(holder['pid'] for holder in status['holders'])
            for address in self.addresses.values():
                self.hc('kill', address)
        finally:
            self.hc('server', 'stop')
            for pid in self.pids:
                self.await_value(lambda: subprocess.run(
                    ['/bin/ps', '-p', str(pid), '-o', 'pid='], stdout=subprocess.DEVNULL).returncode == 1)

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
