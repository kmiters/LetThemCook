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
from ltc_watch import schema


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
                        XDG_RUNTIME_DIR=tmp.name, XDG_CONFIG_HOME=tmp.name)
        self.addresses = {}
        self.pids = set()
        self.watcher = None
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
            conn.execute('INSERT INTO watch_targets VALUES (1,?,?,?)',
                         (self.addresses['chef'], self.env['HC_SESSION'], 'test-space'))
            conn.execute("""INSERT INTO cook_runs(task_id,project_id,space,worktree,base,terminal,
                hc_session,name,profile,launch_state) VALUES(1,1,'test-space',?,'base',?,?,'cook','dev','started')""",
                         (str(self.worktree), self.addresses['cook'], self.env['HC_SESSION']))
        self.fixture('chef', 'mcp', 'mail_peers', {})
        self.fixture('cook', 'mail', 'peers')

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

    def start_watcher(self):
        self.watcher = subprocess.Popen([BIN / 'ltc-watch', '--db', self.db, 'run', 'app', '--interval', '60'],
                                        env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        start_new_session=True)
        self.await_value(lambda: list(self.root.glob('.ltc-watch-*.lock')))

    def stop_watcher(self):
        if self.watcher is not None:
            if self.watcher.poll() is None:
                os.killpg(self.watcher.pid, signal.SIGTERM)
            self.watcher.wait(timeout=10)
            self.watcher = None

    def stop_test_runtime(self):
        try:
            self.stop_watcher()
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

    def test_active_wait_and_idle_wake_after_watcher_restart(self):
        self.start_watcher()
        self.trigger('chef', 'wait')
        self.await_value(lambda: (self.root / 'waiting').exists())
        sent = self.fixture('cook', 'send', 'chef:1', 'active', 'Private fixture body')
        update = self.result('chef')
        self.assertTrue(update['mail_pending'])
        self.assertFalse((self.root / 'chef.notices').exists())
        message = self.fixture('chef', 'mcp', 'mail_receive', {})
        self.assertEqual(message['id'], sent['id'])
        self.fixture('chef', 'mcp', 'mail_acknowledge', {'message_id': message['id'], 'receipt': message['receipt']})

        self.stop_watcher()
        messages = [self.fixture('chef', 'mcp', 'mail_send', {
            'recipient': 'cook:1', 'request_key': f'part-{i}', 'kind': 'information', 'body': f'Private part {i}',
        }) for i in range(3)]
        self.fixture('cook', 'state', 'done')
        with self.assertRaises(subprocess.CalledProcessError) as refusal:
            self.hc('send', '--if', 'idle', self.addresses['cook'], COOK_NOTICE)
        self.assertEqual(json.loads(refusal.exception.stderr)['error']['kind'], 'status_mismatch')
        self.command(BIN / 'ltc-watch', '--db', self.db, 'run', 'app', '--once')
        self.assertFalse((self.root / 'cook.notices').exists())
        self.hc('label', self.addresses['cook'], 'ltc.project=foreign')
        self.fixture('cook', 'state', 'idle')
        self.command(BIN / 'ltc-watch', '--db', self.db, 'run', 'app', '--once')
        self.assertFalse((self.root / 'cook.notices').exists())
        self.hc('label', self.addresses['cook'], 'ltc.project=1')
        self.start_watcher()
        for item in messages:
            self.await_value(lambda: self.fixture('chef', 'mcp', 'mail_status',
                                                  {'message_id': item['id']})['state'] == 'acknowledged')
        self.await_value(lambda: self.hc('get', self.addresses['cook'])['turn'] == 1)
        self.assertEqual((self.root / 'cook.notices').read_text().splitlines(), [json.dumps(COOK_NOTICE)])

        # A fresh commit wakes the already-running watcher before its 60-second scan.
        sent = self.fixture('cook', 'send', 'chef:1', 'idle', 'Another private fixture body')
        self.await_value(lambda: self.fixture('cook', 'mail', 'status', sent['id'])['state'] == 'acknowledged')
        # The active wait above plus one new prompt.
        self.await_value(lambda: self.hc('get', self.addresses['chef'])['turn'] == 2)
        self.assertEqual((self.root / 'chef.notices').read_text().splitlines(), [json.dumps(CHEF_NOTICE)])
