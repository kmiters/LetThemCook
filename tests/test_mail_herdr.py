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
from ltc_watch import schema, watcher_name, watcher_running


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
                        XDG_RUNTIME_DIR=tmp.name, XDG_CONFIG_HOME=tmp.name)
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
        # Only Desktop's inventory is synthetic. Core, registry and mailbox are real.
        self.desktop = self.root / 'herdr-app'
        spaces = {'spaces': [{'id': 'test-space', 'folder': str(self.project), 'tabs': [
            {'id': 'fixture-chef', 'name': supervisor_tab('Chef', 'app'),
             'terminals': [{'terminal': self.addresses['chef']}]}]}]}
        self.desktop.write_text('#!/bin/sh\ncat <<\'EOF\'\n' + json.dumps(spaces) + '\nEOF\n')
        self.desktop.chmod(0o700)
        self.env['PATH'] = str(self.root) + os.pathsep + self.env['PATH']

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
            for pid in self.pids:
                self.await_value(lambda: subprocess.run(
                    ['/bin/ps', '-p', str(pid), '-o', 'pid='], stdout=subprocess.DEVNULL).returncode == 1)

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

        def race(_, *args, timeout):
            self.fixture('cook', 'state', 'working')
            self.await_value(lambda: self.hc('get', self.addresses['cook'])['status']['state'] == 'working')
            try:
                self.hc(*args)
            except subprocess.CalledProcessError as error:
                self.assertEqual(json.loads(error.stderr)['error']['kind'], 'status_mismatch')
                raise
            self.fail('Herdr accepted the input after the Cook became working')

        with patch.dict(os.environ, self.env, clear=True), closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            broker = broker_for(self.db)
            deliver(conn, broker, 1, token, race, clock=lambda: 100)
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
