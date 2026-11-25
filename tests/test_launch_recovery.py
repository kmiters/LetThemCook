from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import json
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from chef_fixture import bind_chef

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from ltc_cook_bridge import CookBridge, serve_one
from ltc_message_binding import bind_chef as bind_mail_chef
from ltc_message_broker import Broker, BrokerError
from ltc_mail_client import broker_for
from ltc_cook_control import get_run
from ltc_finalization import managed_identity, terminal_run
from ltc_space_migration import report_ancestors
import ltc_resume
import ltc_launch
import ltc_finalization
import ltc_services
from types import SimpleNamespace

USAGE_BIN = Path(os.environ.get('LTC_TEST_USAGE_BIN', BIN)).resolve()
HAS_USAGE = (USAGE_BIN / 'ltc_usage_attribution.py').is_file()


class LaunchRecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.git = shutil.which('git')
        subprocess.run([self.git, 'init', '-q', self.project], check=True)
        (self.project / 'tracked').write_text('base')
        subprocess.run([self.git, '-C', self.project, 'add', 'tracked'], check=True)
        subprocess.run([self.git, '-C', self.project, '-c', 'user.name=Test', '-c',
                        'user.email=test@example.invalid', 'commit', '-qm', 'base'], check=True)
        self.db = self.root / 'registry.sqlite'
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                        HC_TERMINAL_ID='chef', HC_SESSION='launch-recovery-fixture', LTC_DB=str(self.db),
                        FIXTURE=str(self.root), REAL_GIT=self.git)
        self.env.pop('HC_SOCKET', None)
        self.env.pop('LTC_USAGE_PROVENANCE', None)
        (self.root / 'codex').symlink_to('/usr/bin/false')
        self.script('git', """import os, signal, sqlite3, subprocess, sys
argv = [os.environ['REAL_GIT'], *sys.argv[1:]]
if sys.argv[-4:-2] == ['worktree', 'list'] and os.environ.get('GIT_FAULT') == 'rebind-at-launch':
    with sqlite3.connect(os.environ['LTC_DB']) as conn:
        if conn.execute('SELECT 1 FROM cook_launches WHERE generation=2 AND terminal_intent_at IS NULL').fetchone():
            conn.execute("UPDATE watch_targets SET chef='chef-new'")
if sys.argv[-4:-2] == ['worktree', 'list'] and os.environ.get('GIT_FAULT') == 'resume-crash':
    with sqlite3.connect(os.environ['LTC_DB']) as conn:
        if conn.execute('SELECT 1 FROM cook_launches WHERE generation=2 AND terminal_intent_at IS NULL').fetchone():
            os.kill(os.getppid(), signal.SIGKILL)
            sys.exit(39)
if sys.argv[3:5] == ['worktree', 'add'] and os.environ.get('GIT_FAULT'):
    if os.environ['GIT_FAULT'] == 'before':
        sys.exit(37)
    result = subprocess.run(argv)
    if not result.returncode and os.environ['GIT_FAULT'] == 'crash':
        os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(result.returncode or 38)
os.execv(argv[0], argv)
""")
        self.script('hc', """import json, os, sqlite3, sys, time
from pathlib import Path
root = Path(os.environ['FIXTURE'])
cmd, *args = sys.argv[1:]
if cmd == 'get' and os.environ.get('HC_PAUSE_AFTER_CLAIM'):
    with sqlite3.connect(os.environ['LTC_DB']) as conn:
        found = conn.execute("SELECT 1 FROM cook_start_attempts WHERE state='spawning'").fetchone()
    if found:
        (root / 'spawn-phase').touch()
        for _ in range(400):
            if (root / 'release').exists():
                break
            time.sleep(.025)
if cmd == 'get' and len(args) == 1 and args[0].startswith('chef'):
    if os.environ.get('HC_REBIND_SPACE'):
        with sqlite3.connect(os.environ['LTC_DB']) as conn:
            conn.execute('UPDATE projects SET space=?', (os.environ['HC_REBIND_SPACE'],))
            conn.execute('UPDATE watch_targets SET space=?', (os.environ['HC_REBIND_SPACE'],))
        print(os.environ['TEST_CHEF'])
    else:
        if os.environ.get('HC_REBIND_CHEF'):
            with sqlite3.connect(os.environ['LTC_DB']) as conn:
                conn.execute("UPDATE watch_targets SET chef='chef-new'")
        print(os.environ['TEST_CHEF'])
elif cmd == 'get':
    if mode := os.environ.get('HC_GET_FAULT'):
        messages = {
            'eperm': 'Operation not permitted (os error 1)',
            'eacces': 'Permission denied (os error 13)',
        }
        message = ('cannot open core lock: ' + messages[mode]
                   if mode in messages else 'core is unavailable')
        print(json.dumps({'error': {'kind': 'unavailable', 'message': message,
                                    'hint': 'private fixture detail'}}), file=sys.stderr)
        sys.exit(5)
    terminal = json.loads((root / (args[0] + '.terminal')).read_text())
    if os.environ.get('HC_CHANGE_GENERATION'):
        with sqlite3.connect(os.environ['LTC_DB']) as conn:
            conn.execute('UPDATE cook_launches SET generation=generation+1 WHERE run_id=1')
    if os.environ.get('HC_TERMINAL_PID'):
        terminal['pid'] = int(os.environ['HC_TERMINAL_PID'])
    print(json.dumps(terminal))
elif cmd == 'ls':
    filters = dict(args[i+1].split('=', 1) for i, flag in enumerate(args) if flag == '--label')
    terminals = [json.loads(path.read_text()) for path in root.glob('*.terminal')]
    # Herdr's list response omits the labels returned by get.
    print(json.dumps({'terminals': [{'address': t['address']} for t in terminals
                                    if filters.items() <= t['labels'].items()]}))
else:
    assert cmd == 'run', args
    if os.environ.get('HC_CHECK_BIND_LOCK'):
        try:
            with sqlite3.connect(os.environ['LTC_DB'], timeout=0) as conn:
                conn.execute("UPDATE watch_targets SET chef='chef-new'")
        except sqlite3.OperationalError:
            (root / 'binding-locked').touch()
        mailbox = Path(os.environ['LTC_DB'] + '.mail') / 'messages.sqlite'
        try:
            with sqlite3.connect(mailbox, timeout=0) as conn:
                conn.execute("UPDATE registry_binding SET identity_hash=identity_hash")
        except sqlite3.OperationalError:
            (root / 'mail-locked').touch()
    flags = args[:args.index('--')]
    command = args[args.index('--') + 1:]
    if len(command) > 1 and command[1].endswith('ltc_passive_start.py'):
        (root / 'passive-argv').write_text(json.dumps(command))
        command = command[6:]
    (root / 'launch-argv').write_text(json.dumps(command))
    labels = dict(flags[i+1].split('=', 1) for i, value in enumerate(flags) if value == '--label')
    run = labels['ltc.run']
    generation = labels['ltc.generation']
    base = root / (run + '.called')
    suffix = '' if not base.exists() else 'g' + generation
    (root / (run + suffix + '.called')).touch(exist_ok=False)
    mode = os.environ.get('HC_FAULT')
    if mode == 'absent':
        sys.exit(22)
    terminal = {'address': 't' + run + suffix, 'state': 'live', 'labels': labels, 'status': {'state': 'idle'}}
    if mode == 'sent':
        terminal['first_message'] = {'sent': True}
    path = root / (terminal['address'] + '.terminal')
    path.write_text(json.dumps(terminal))
    if mode == 'pause':
        for _ in range(200):
            if (root / 'release').exists():
                break
            time.sleep(.025)
    print('malformed JSON' if mode == 'lost' else json.dumps(terminal))
""")
        self.command('ltc-db', 'project', 'add', 'app', str(self.project), '--space', 'sp')
        bind_chef(self.env, 'sp')
        self.command('ltc-db', 'task', 'add', 'app', 'First task')

    def script(self, name, body):
        path = self.root / name
        path.write_text('#!/usr/bin/env python3\n' + body)
        path.chmod(0o755)

    def command(self, tool, *args, env=None, cwd=None):
        return subprocess.run([BIN / tool, *args], text=True, capture_output=True,
                              env=self.env if env is None else env, cwd=cwd, timeout=15)

    def cook(self, task='1', *args, **env):
        result = self.command('ltc-cook', 'app', task, *args, env=self.env | env)
        self.assertTrue(result.stdout or result.stderr)
        return result.returncode, json.loads(result.stdout if not result.returncode else result.stderr)

    def sql(self, command, *args):
        with sqlite3.connect(self.db) as conn:
            return conn.execute(command, args).fetchall()

    def tree(self, name='task-1'):
        return self.project / '.letthemcook' / 'worktrees' / name

    def poll_for(self, path):
        for _ in range(150):
            if path.exists():
                return
            time.sleep(.02)
        self.fail(f'Fixture never created {path.name}')

    def test_private_cook_bridge_uses_the_verified_launch(self):
        private = self.root / 'private'
        private.mkdir(mode=0o700)
        broker = Broker(private / 'mail.sqlite')
        broker.initialize()
        with patch.dict(os.environ, self.env, clear=True):
            chef = bind_mail_chef(broker, self.db, 1, self.project, expected_generation=0)

        added = self.command('ltc-db', 'task', 'add', 'app', 'Second task')
        self.assertEqual(added.returncode, 0, added.stderr)
        for run_id in (1, 2):
            code, receipt = self.cook(str(run_id))
            self.assertEqual((code, receipt['run_id']), (0, run_id))
            delivery = receipt['launch']['delivery']
            worktree = Path(receipt['worktree'])
            channel = private / f'channel-{run_id}'
            channel.mkdir(mode=0o700)

            with patch.dict(os.environ, self.env, clear=True):
                with self.assertRaisesRegex(ValueError, 'binding does not match'):
                    CookBridge.bind(self.db, delivery, broker, worktree)

            worker_env = self.env | {'HC_TERMINAL_ID': f't{run_id}'}
            with patch.dict(os.environ, worker_env, clear=True):
                bridge = CookBridge.bind(self.db, delivery, broker, worktree)
                with self.assertRaisesRegex(BrokerError, '^invalid_request$'):
                    bridge.dispatch({'operation': 'exec', 'arguments': {'argv': ['hc', 'ls']}})
                with self.assertRaisesRegex(BrokerError, '^invalid_request$'):
                    bridge.dispatch({'operation': 'report', 'arguments': {'run_id': 1}})
                with self.assertRaisesRegex(BrokerError, '^invalid_request$'):
                    bridge.dispatch({'operation': 'send', 'arguments': {
                        'recipient': 'chef:1', 'request_key': 'forged', 'kind': 'information',
                        'body': 'forged', 'sender': 'cook:999'}})
                with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                    bridge.dispatch({'operation': 'pending', 'arguments': {}})

                fd = os.open(channel, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    protected = private / 'host-only'
                    protected.write_text('{"operation":"ack","arguments":{}}')
                    for key, link in (('a' * 32, os.symlink), ('b' * 32, os.link)):
                        link(protected, channel / ('request-' + key))
                        self.assertTrue(serve_one(fd, bridge))
                        self.assertIn('error', json.loads((channel / ('response-' + key)).read_text()))
                    self.assertEqual(protected.read_text(), '{"operation":"ack","arguments":{}}')
                    self.assertEqual(self.sql('SELECT ack_at FROM cook_launches WHERE run_id=?', run_id), [(None,)])

                    def guest(*args):
                        command = [sys.executable, BIN / 'ltc-cook-bridge', *args]
                        with subprocess.Popen(command, env={'LTC_COOK_CHANNEL': str(channel)},
                                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                            try:
                                for _ in range(200):
                                    if child.poll() is not None:
                                        break
                                    serve_one(fd, bridge)
                                    time.sleep(0.02)
                                else:
                                    self.fail('Cook bridge client did not exit')
                                stdout, stderr = child.communicate(timeout=4)
                            finally:
                                if child.poll() is None:
                                    child.terminate()
                                    child.communicate(timeout=5)
                        self.assertEqual(child.returncode, 0, (stdout, stderr))
                        return json.loads(stdout)

                    self.assertEqual(guest('ack')['run_id'], run_id)
                    normal = self.command('ltc-mailbox', '--db', self.db, 'peers',
                                          env=worker_env, cwd=worktree)
                    self.assertEqual(normal.returncode, 0, normal.stderr)
                    if run_id == 2:
                        self.assertIn('cook:1', {item['address'] for item in json.loads(normal.stdout)})
                    report = guest('report', '--outcome', 'isolated', '--validation', 'verified bridge')
                    self.assertEqual(report['run_id'], run_id)
                    recipient = 'chef:1' if run_id == 1 else 'cook:1'
                    self.assertIn('id', bridge.dispatch({'operation': 'send', 'arguments': {
                        'recipient': recipient, 'request_key': f'from-{run_id}', 'kind': 'information',
                        'body': 'bridge payload'}}))
                finally:
                    os.close(fd)

        self.assertEqual(self.sql('SELECT run_id,outcome FROM cook_reports ORDER BY run_id'),
                         [(1, 'isolated'), (2, 'isolated')])
        with patch.dict(os.environ, self.env, clear=True):
            message = chef({'operation': 'receive'})
        self.assertEqual((message['sender'], message['body']), ('cook:1', 'bridge payload'))
        with sqlite3.connect(broker.path) as conn:
            self.assertEqual(conn.execute(
                "SELECT sender FROM messages WHERE recipient='cook:1'").fetchall(), [('cook:2',)])

    def test_parallel_distinct_tasks_and_duplicate_during_launch(self):
        added = self.command('ltc-db', 'task', 'add', 'app', 'Second task')
        self.assertEqual(added.returncode, 0, added.stderr)
        with subprocess.Popen([BIN / 'ltc-cook', 'app', '1'], env=self.env | {'HC_FAULT': 'pause'},
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            try:
                self.poll_for(self.root / 't1.terminal')
                with subprocess.Popen([BIN / 'ltc-cook', 'app', '2'], env=self.env, text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second:
                    try:
                        code, duplicate = self.cook('1', 'alternate')
                        self.assertEqual((code, duplicate['error'], duplicate['run_id']), (1, 'launch_in_progress', 1))
                        self.assertFalse(self.tree('alternate').exists())
                    finally:
                        (self.root / 'release').touch()
                        second_stdout, second_stderr = second.communicate(timeout=15)
                    self.assertEqual(second.returncode, 0, second_stderr)
                    self.assertEqual(json.loads(second_stdout)['run_id'], 2)
            finally:
                (self.root / 'release').touch()
                stdout, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)['run_id'], 1)
        self.assertEqual(self.sql('SELECT task_id FROM cook_runs ORDER BY id'), [(1,), (2,)])

    def test_restart_after_git_add_adopts_only_its_tagged_checkout(self):
        result = self.command('ltc-cook', 'app', '1', env=self.env | {'GIT_FAULT': 'crash'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.tree() / 'tracked').read_text(), 'base')
        self.assertEqual(self.sql('SELECT stage FROM cook_launches'), [('git_requested',)])
        code, run = self.cook('1', 'different-name')
        self.assertEqual((code, run['run_id'], run['worktree']), (0, 1, str(self.tree())))
        self.assertFalse(self.tree('different-name').exists())
        self.assertEqual(self.sql('SELECT COUNT(*) FROM worktree_origins'), [(1,)])

    def test_restart_after_reserving_resume_reuses_successor_and_its_worktree(self):
        launched = self.cook()[1]
        terminal_path = self.root / 't1.terminal'
        terminal = json.loads(terminal_path.read_text())
        terminal_path.write_text(json.dumps({**terminal, 'state': 'finished'}))
        uncommitted = self.tree() / 'uncommitted'
        uncommitted.write_text('preserve during resume')
        interrupted = self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'resume-crash'})
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertEqual(self.sql('SELECT stage FROM cook_launches WHERE generation=2'), [('git_ready',)])
        self.assertFalse((self.root / '2.called').exists())

        result = self.command('ltc-resume', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = json.loads(result.stdout)
        self.assertEqual((resumed['run_id'], resumed['previous_run_id'], resumed['worktree']),
                         (2, 1, launched['worktree']))
        self.assertEqual(self.sql('SELECT resumed_from FROM cook_runs ORDER BY id'), [(None,), (1,)])
        self.assertEqual(uncommitted.read_text(), 'preserve during resume')
        self.assertTrue((self.root / '2.called').exists())

    def prepare_space_migration(self, *args, review=True):
        launched = self.cook('1', *args)[1]
        result = self.command('ltc-launch-ack', '--db', str(self.db), launched['launch']['delivery'],
                              cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1'})
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.root / 't1.terminal'
        terminal = json.loads(path.read_text())
        terminal.update(state='finished', cwd=str(self.tree()))
        path.write_text(json.dumps(terminal))
        self.assertEqual(self.command('ltc-db', 'project', 'update', 'app', '--space', 'sp-new').returncode, 0)
        bind_chef(self.env, 'sp-new')
        broker_for(self.db).bind_registry(self.sql('SELECT token FROM registry_identity')[0][0])
        if review:
            page = self.command('ltc-resume', '--review-page', '0', '1')
            self.assertEqual(page.returncode, 0, page.stderr)
            data = json.loads(page.stdout)
            while not data['complete']:
                page = self.command('ltc-resume', '--review-page', str(data['next_offset']), '1')
                self.assertEqual(page.returncode, 0, page.stderr)
                data = json.loads(page.stdout)
            confirmation = self.command('ltc-resume', '--confirm-review', data['fingerprint'], '1')
            self.assertEqual(confirmation.returncode, 0, confirmation.stderr)
        return launched, path

    def test_space_migration_requires_explicit_complete_review(self):
        self.prepare_space_migration(review=False)
        refused = self.command('ltc-resume', '1')
        self.assertIn('review is absent', refused.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        digest = json.loads(page.stdout)['fingerprint']
        confirmed = self.command('ltc-resume', '--confirm-review', digest, '1')
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        result = self.command('ltc-resume', '1')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_migration_requires_chef_process_origin_for_cli_and_tool(self):
        self.prepare_space_migration(review=False)
        mailbox = self.db.with_name(self.db.name + '.mail') / 'messages.sqlite'
        with sqlite3.connect(mailbox) as conn:
            conn.execute("""INSERT INTO messages(id,sender,recipient,request_key,kind,body,queued_at)
                VALUES ('private-message','cook:1','chef:1','request','information','private-review-body',1)""")
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        fingerprint = json.loads(page.stdout)['fingerprint']
        self.assertIn('private-review-body', page.stdout)
        chef = json.loads(self.env['TEST_CHEF'])
        for pid in (None, 99999999):
            invalid = dict(chef)
            if pid is None:
                invalid.pop('pid')
            else:
                invalid['pid'] = pid
            env = self.env | {'TEST_CHEF': json.dumps(invalid)}
            for args in (('--review-page', '0'), ('--confirm-review', fingerprint), ()):
                result = self.command('ltc-resume', *args, '1', env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('private-review-body', result.stdout + result.stderr)
            for name, fields in (('migration_inspect', {'run_id': 1, 'review_page': 0}),
                                 ('migration_confirm', {'run_id': 1, 'confirm_review': fingerprint}),
                                 ('resume', {'run_id': 1})):
                request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': fields}}
                result = subprocess.run([sys.executable, '-I', str(BIN / 'ltc_chef_tools.py'),
                                         'codex', str(self.db), 'app', str(self.project)],
                                        input=json.dumps(request) + '\n', env=env, text=True,
                                        capture_output=True, timeout=15, check=True)
                self.assertTrue(json.loads(result.stdout)['result']['isError'])
                self.assertNotIn('private-review-body', result.stdout + result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertEqual(self.sql('SELECT confirmed FROM migration_reviews'), [(0,)])
        self.assertEqual(self.command('ltc-resume', '--confirm-review', fingerprint, '1').returncode, 0)
        self.assertEqual(self.command('ltc-resume', '1').returncode, 0)

    def test_migration_blocks_uninspectable_active_approval(self):
        self.prepare_space_migration(review=False)
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        fingerprint = json.loads(page.stdout)['fingerprint']
        mailbox = self.db.with_name(self.db.name + '.mail') / 'messages.sqlite'
        with sqlite3.connect(mailbox) as conn:
            conn.execute("""INSERT INTO approvals(id,sender,recipient,request_key,payload_hash,expires,used)
                VALUES ('approval','chef:1','cook:1','request','private-hash',?,0)""",
                         (int(time.time()) + 3600,))
        for args in (('--review-page', '0'), ('--confirm-review', fingerprint), ()):
            result = self.command('ltc-resume', *args, '1')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('uninspectable active approval', result.stderr)
            self.assertNotIn('private-hash', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        with sqlite3.connect(mailbox) as conn:
            conn.execute('UPDATE approvals SET expires=0')
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)

    def test_space_migration_refuses_unavailable_mailbox(self):
        self.prepare_space_migration()
        mailbox = self.db.with_name(self.db.name + '.mail') / 'messages.sqlite'
        mailbox.rename(mailbox.with_name('unavailable.sqlite'))
        result = self.command('ltc-resume', '1')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_space_migration_retry_requires_current_review(self):
        self.prepare_space_migration()
        self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'resume-crash'})
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE managed_cache_uses(run_id INTEGER, approval TEXT)')
            conn.execute("INSERT INTO managed_cache_uses VALUES (1, 'changed')")
        result = self.command('ltc-resume', '1')
        self.assertIn('review is absent or changed', result.stderr)
        self.assertFalse((self.root / '2.called').exists())

    def test_space_migration_rejects_changed_authorization(self):
        self.prepare_space_migration()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE managed_cache_uses(run_id INTEGER, approval TEXT)')
            conn.execute("INSERT INTO managed_cache_uses VALUES (1, 'new authorization')")
        refused = self.command('ltc-resume', '1')
        self.assertIn('review is absent or changed', refused.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_space_migration_review_pages_and_mail_changes(self):
        self.prepare_space_migration(review=False)
        mailbox = self.db.with_name(self.db.name + '.mail') / 'messages.sqlite'
        with sqlite3.connect(mailbox) as conn:
            conn.execute("INSERT OR IGNORE INTO principals(address,project_id,task_id,generation) VALUES ('cook:1',1,1,1)")
            conn.execute("INSERT OR IGNORE INTO principals(address,project_id,task_id,generation) VALUES ('chef:1',1,NULL,1)")
            for i in range(21):
                conn.execute("INSERT INTO messages(id,sender,recipient,request_key,kind,body,queued_at) VALUES (?, 'chef:1','cook:1',?,'information',?,1)", (str(i), str(i), 'message ' + str(i)))
        first = json.loads(self.command('ltc-resume', '--review-page', '0', '1').stdout)
        self.assertEqual((len(first['entries']), first['complete']), (1, False))
        premature = self.command('ltc-resume', '--confirm-review', first['fingerprint'], '1')
        self.assertIn('incomplete or changed', premature.stderr)
        last = first
        while not last['complete']:
            last = json.loads(self.command('ltc-resume', '--review-page', str(last['next_offset']), '1').stdout)
        self.assertEqual(self.command('ltc-resume', '--confirm-review', last['fingerprint'], '1').returncode, 0)
        with sqlite3.connect(mailbox) as conn:
            conn.execute("UPDATE messages SET acknowledged_at=2 WHERE id='0'")
        refused = self.command('ltc-resume', '1')
        self.assertIn('review is absent or changed', refused.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_migration_review_reassembles_large_valid_mail(self):
        self.prepare_space_migration(review=False)
        broker = broker_for(self.db)
        chef = broker.activate('chef:1', 1, expected_generation=broker.generation('chef:1'))
        broker.activate('cook:1', 1, task_id=1, expected_generation=broker.generation('cook:1'))
        body = '\x01' * 16000
        broker.send(chef['credential'], 'cook:1', 'large-message', 'information', body)
        offset = 0
        fragments = []
        while True:
            result = self.command('ltc-resume', '--review-page', str(offset), '1')
            self.assertEqual(result.returncode, 0, result.stderr)
            page = json.loads(result.stdout)
            for entry in page['entries']:
                if entry['type'] == 'record_fragment':
                    fragments.append(entry)
            if not page['complete']:
                refusal = self.command('ltc-resume', '--confirm-review', page['fingerprint'], '1')
                self.assertIn('incomplete or changed', refusal.stderr)
                offset = page['next_offset']
            else:
                break
        self.assertGreater(len(fragments), 1)
        self.assertEqual([f['fragment_index'] for f in fragments], list(range(len(fragments))))
        record = json.loads(''.join(f['json_fragment'] for f in fragments))
        self.assertEqual(record['record']['body'], body)
        self.assertEqual(self.command('ltc-resume', '--confirm-review', page['fingerprint'], '1').returncode, 0)
        resumed = self.command('ltc-resume', '1')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)

    def test_dispatch_refuses_chef_rebinding_after_verification(self):
        result = self.command('ltc-cook', 'app', '1', env=self.env | {'HC_REBIND_CHEF': '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / '1.called').exists())

    def test_dispatch_retry_refuses_chef_rebinding_after_verification(self):
        self.command('ltc-cook', 'app', '1', env=self.env | {'GIT_FAULT': 'crash'})
        result = self.command('ltc-cook', 'app', '1', env=self.env | {'HC_REBIND_CHEF': '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / '1.called').exists())

    def test_space_migration_preserves_predecessor_and_reconciles_retry(self):
        launched, terminal = self.prepare_space_migration()
        (self.tree() / 'uncommitted').write_text('keep')
        result = self.command('ltc-resume', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = json.loads(result.stdout)
        self.assertEqual((resumed['run_id'], resumed['previous_run_id']), (2, 1))
        self.assertEqual(self.sql('SELECT id,space,resumed_from FROM cook_runs ORDER BY id'),
                         [(1, 'sp', None), (2, 'sp-new', 1)])
        self.assertEqual(self.sql('SELECT predecessor,successor,old_space,new_space FROM cook_space_migrations'),
                         [(1, 2, 'sp', 'sp-new')])
        self.assertEqual((self.tree() / 'uncommitted').read_text(), 'keep')
        self.assertEqual(json.loads(terminal.read_text())['labels']['herdr.space'], 'sp')
        args = json.loads((self.root / 'launch-argv').read_text())
        self.assertIn('Previous run mail remains in its original mailbox', args[-1])
        self.assertEqual(len(list(self.root.glob('*.called'))), 2)
        retry = self.command('ltc-resume', '1')
        self.assertEqual(json.loads(retry.stderr)['error'], 'brief_delivery_unknown')
        self.assertEqual(len(list(self.root.glob('*.called'))), 2)

    def test_space_migration_starts_fresh_claude_conversation(self):
        self.script('claude', 'pass\n')
        launched, _ = self.prepare_space_migration('--harness', 'claude')
        refused = self.command('ltc-resume', '1', '--native')
        self.assertIn('requires a fresh conversation', refused.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        result = self.command('ltc-resume', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = json.loads(result.stdout)
        self.assertEqual(resumed['conversation'], 'fresh')
        self.assertNotEqual(resumed['claude_session_id'], launched['claude_session_id'])
        self.assertNotIn('--resume', json.loads((self.root / 'launch-argv').read_text()))

    def test_space_migration_rejects_rebinding_after_initial_read(self):
        self.prepare_space_migration()
        result = self.command('ltc-resume', '1', env=self.env | {'HC_REBIND_SPACE': 'sp-third'})
        self.assertIn('project Space changed', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_space_migrations'), [(0,)])

    def test_space_migration_rejects_new_binding_before_verification(self):
        self.prepare_space_migration()
        original = ltc_resume.verify_callback
        chef = json.loads(self.env['TEST_CHEF'])
        chef['labels']['herdr.space'] = 'sp-third'

        def rebind(conn, project_id, address, **kwargs):
            with conn:
                conn.execute("UPDATE projects SET space='sp-third' WHERE id=?", (project_id,))
                conn.execute("UPDATE watch_targets SET space='sp-third' WHERE project_id=?", (project_id,))
            return original(conn, project_id, address, **kwargs)

        with patch.dict(os.environ, self.env | {'TEST_CHEF': json.dumps(chef)}, clear=True), \
                patch.object(sys, 'argv', ['ltc-resume', '1']), \
                patch.object(ltc_resume, 'verify_callback', side_effect=rebind):
            with self.assertRaisesRegex(ValueError, 'project Space changed'):
                ltc_resume.main()
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_space_migrations'), [(0,)])

    def test_space_migration_retry_rejects_rebinding_after_initial_read(self):
        self.prepare_space_migration()
        self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'resume-crash'})
        result = self.command('ltc-resume', '1', env=self.env | {'HC_REBIND_SPACE': 'sp-third'})
        self.assertIn('project Space changed', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(2,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_space_migrations'), [(1,)])
        self.assertFalse((self.root / '2.called').exists())

    def test_space_migration_requires_matching_finished_terminal_and_ack(self):
        launched, path = self.prepare_space_migration()
        terminal = json.loads(path.read_text())
        for change in ({'state': 'live'}, {'cwd': '/different'},
                       {'labels': terminal['labels'] | {'ltc.delivery': 'different'}}):
            path.write_text(json.dumps(terminal | change))
            result = self.command('ltc-resume', '1')
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        path.write_text(json.dumps(terminal))
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_launches SET ack_at=NULL WHERE run_id=1')
        result = self.command('ltc-resume', '1')
        self.assertIn('acknowledged', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_space_migration_rejects_changed_worktree_origin(self):
        self.prepare_space_migration()
        admin = subprocess.check_output(['git', '-C', self.tree(), 'rev-parse', '--absolute-git-dir'],
                                        text=True).strip()
        (Path(admin) / 'ltc-worktree-origin').write_text('different origin')
        result = self.command('ltc-resume', '1')
        self.assertIn('creation identity is unverified', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertTrue(self.tree().exists())

    def test_space_migration_reconciles_interruption_without_duplicate(self):
        self.prepare_space_migration()
        args = ('ltc-resume', '1')
        result = self.command(*args, env=self.env | {'GIT_FAULT': 'resume-crash'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sql('SELECT successor FROM cook_space_migrations'), [(2,)])
        self.assertFalse((self.root / '2.called').exists())
        retry = self.command(*args)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout)['run_id'], 2)
        self.assertEqual(len(list(self.root.glob('*.called'))), 2)

    def test_retained_finalization_waits_for_owned_preview_withdrawal(self):
        identity = {'run': {'checkout': str(self.project)}, 'admin': [str(self.root)],
                    'origin_run_id': 1, 'terminals': []}
        run = {'id': 1, 'task_id': 1, 'project_id': 1, 'task_status': 'done',
               'worktree': str(self.tree())}
        saved = {'identity': json.dumps(identity), 'integrated_at': 'yes', 'source_commit': 'commit',
                 'target_after': 'commit', 'target': 'refs/heads/main', 'terminal_intent_at': None,
                 'removal_intent_at': None, 'cache_intent_at': None}
        args = SimpleNamespace(source_commit='commit', target_after='commit')
        service_path = ltc_services.service_db(self.db)
        with closing(ltc_services.registry(service_path)) as service:
            ltc_services.initialize(service)
            service.execute("INSERT INTO services(key,spec,generation,enabled) VALUES ('task:1:1','{}',1,1)")
            service.commit()
        with sqlite3.connect(self.db) as conn, ExitStack() as stack:
            conn.execute('CREATE TABLE cook_finalizations (run_id INTEGER PRIMARY KEY, retained_at TEXT, completed_at TEXT, problem TEXT, problem_at TEXT)')
            conn.execute('INSERT INTO cook_finalizations(run_id) VALUES (1)')
            for name, value in {'read_cache': None, 'location': self.root, 'removal_verified': False,
                                'confirm_integration': 'tip', 'retained_worktree': True,
                                'no_pending_reviews': None, 'get_run': run, 'select_checkout': self.project,
                                'managed_identity': identity, 'deploy_integrated_branch': None}.items():
                stack.enter_context(patch.object(ltc_finalization, name, return_value=value))
            with self.assertRaisesRegex(ValueError, 'withdrawal is pending'):
                ltc_finalization.finish(conn, self.db, run, identity, saved, args)
            self.assertIsNone(conn.execute('SELECT completed_at FROM cook_finalizations').fetchone()[0])
            with sqlite3.connect(service_path) as service:
                self.assertEqual(service.execute('SELECT enabled,generation FROM services').fetchone(), (0, 2))
                service.execute('UPDATE services SET observation=?', (json.dumps({'generation': 2, 'state': 'stopped'}),))
            ltc_finalization.finish(conn, self.db, run, identity, saved, args)
            self.assertIsNotNone(conn.execute('SELECT completed_at FROM cook_finalizations').fetchone()[0])

    def test_resume_holds_binding_through_herdr_request(self):
        self.prepare_space_migration()
        result = self.command('ltc-resume', '1', env=self.env | {'HC_CHECK_BIND_LOCK': '1'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'binding-locked').exists())
        self.assertTrue((self.root / 'mail-locked').exists())
        self.assertEqual(self.sql('SELECT chef FROM watch_targets'), [('chef',)])

    def test_terminal_receipt_rejects_an_old_generation(self):
        self.cook()
        terminal = json.loads((self.root / 't1.terminal').read_text())
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            run = dict(conn.execute('SELECT * FROM cook_runs WHERE id=1').fetchone())
            launch = ltc_launch.lookup(conn, 1)
            token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
            conn.execute('UPDATE cook_launches SET generation=generation+1 WHERE run_id=1')
            conn.commit()
            before = dict(conn.execute('SELECT * FROM cook_launches WHERE run_id=1').fetchone())
            with self.assertRaisesRegex(ltc_launch.Conflict, 'launch_generation_changed'):
                ltc_launch.terminal_receipt(conn, run, launch, terminal, token, ack=True)
            self.assertEqual(dict(conn.execute('SELECT * FROM cook_launches WHERE run_id=1').fetchone()), before)
            self.assertFalse(conn.in_transaction)
            current = ltc_launch.lookup(conn, 1)
            ltc_launch.terminal_receipt(conn, run, current, terminal, token, ack=True)
            self.assertIsNotNone(ltc_launch.lookup(conn, 1)['ack_at'])

    def test_passive_start_rechecks_binding_and_runs_once(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        self.assertEqual(command[1], str(BIN / 'ltc_passive_start.py'))
        (self.root / 'codex').unlink()
        self.script('codex', """import os
from pathlib import Path
Path(os.environ['FIXTURE'], 'harness-started').touch()
""")
        no_pid = subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1'},
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(no_pid.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        worker_env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())}
        foreign = subprocess.run(command, cwd=self.tree(),
                                 env=worker_env | {'HC_TERMINAL_PID': '99999999'},
                                 capture_output=True, text=True, timeout=15)
        self.assertNotEqual(foreign.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE watch_targets SET chef='chef-new'")
        stale = subprocess.run(command, cwd=self.tree(), env=worker_env,
                               capture_output=True, text=True, timeout=15)
        self.assertNotEqual(stale.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        self.assertEqual(self.sql('SELECT run_id,generation,terminal,state FROM cook_start_attempts'),
                         [(1, 1, 't1', 'refused_unstarted')])
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE watch_targets SET chef='chef'")
        result = subprocess.run(command, cwd=self.tree(), env=worker_env,
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())

    def test_passive_start_records_spawn_and_blocks_duplicate(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        self.script('codex', """import os
from pathlib import Path
Path(os.environ['FIXTURE'], 'harness-started').touch()
""")
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())}
        result = subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'harness-started').exists())
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('spawning',)])
        (self.root / 'harness-started').unlink()
        duplicate = subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('spawning',)])

    def test_passive_start_records_definitive_spawn_failure(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())}
        result = subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('refused_unstarted',)])

    def test_verified_unstarted_attempt_retries_without_removing_history(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())}
        refused = subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('refused_unstarted',)])
        terminal_path = self.root / 't1.terminal'
        terminal = json.loads(terminal_path.read_text())
        terminal['state'] = 'finished'
        terminal_path.write_text(json.dumps(terminal))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        old_hash = self.sql('SELECT request_hash FROM cook_launches')[0][0]
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_launches SET deadline=0, recoveries=3')
        self.assertEqual(self.command('ltc-db', 'task', 'update', '1', '--intent', 'Updated dispatch brief').returncode, 0)
        retried = self.command('ltc-cook', 'app', '1')
        self.assertEqual(retried.returncode, 0, retried.stderr)
        result = json.loads(retried.stdout)
        self.assertEqual(result['herdr']['address'], 't1g2')
        self.assertEqual(result['launch']['generation'], 2)
        self.assertEqual(self.sql('SELECT request_hash FROM cook_start_attempts'), [(old_hash,)])
        self.assertNotEqual(self.sql('SELECT request_hash FROM cook_launches')[0][0], old_hash)
        self.assertIn('Updated dispatch brief', json.loads((self.root / 'launch-argv').read_text())[-1])
        self.assertTrue(terminal_path.exists())
        self.assertTrue(self.tree().exists())
        self.assertEqual(self.sql('SELECT generation,terminal,state FROM cook_start_attempts'),
                         [(1, 't1', 'refused_unstarted')])

    def test_retried_unstarted_attempt_can_be_reconciled_without_stopping_new_cook(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        refused = subprocess.run(command, cwd=self.tree(),
                                 env=self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())},
                                 capture_output=True, text=True, timeout=15)
        self.assertNotEqual(refused.returncode, 0)
        old = self.root / 't1.terminal'
        old.write_text(json.dumps(json.loads(old.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        retry = self.command('ltc-cook', 'app', '1')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        current = self.root / 't1g2.terminal'
        self.assertTrue(current.exists())
        self.script('hc', """import os, sys
from pathlib import Path
p = Path(os.environ['FIXTURE']) / (sys.argv[2] + '.terminal')
if sys.argv[1] == 'get':
    if not p.exists(): sys.exit(3)
    print(p.read_text())
elif sys.argv[1] == 'rm': p.unlink()
else: sys.exit(9)
""")
        status = self.command('ltc-status', '--pending-close', 'app')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual([item['terminal'] for item in json.loads(status.stdout)['attempts']], ['t1'])
        result = self.command('ltc-cook-control', 'close-attempts', '1')
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)['attempts'], 1)
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        self.assertTrue(self.tree().exists())

    def test_verified_unstarted_migration_retries_with_expired_budget(self):
        self.prepare_space_migration()
        resumed = self.command('ltc-resume', '1')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        refused = subprocess.run(command, cwd=self.tree(),
                                 env=self.env | {'HC_TERMINAL_ID': 't2', 'HC_TERMINAL_PID': str(os.getpid())},
                                 capture_output=True, text=True, timeout=15)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts WHERE run_id=2'), [('refused_unstarted',)])
        path = self.root / 't2.terminal'
        path.write_text(json.dumps(json.loads(path.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_launches SET deadline=0, recoveries=3, blocked=1, problem='recovery_budget_exhausted' WHERE run_id=2")
        retried = self.command('ltc-resume', '1')
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(json.loads(retried.stdout)['herdr']['address'], 't2g3')
        self.assertEqual(self.sql('SELECT note FROM cook_launch_decisions'), [])
        self.assertTrue(path.exists())
        self.assertTrue(self.tree().exists())

    def test_blocked_unstarted_dispatch_preserves_other_blocks(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())},
                       capture_output=True, text=True, timeout=15)
        path = self.root / 't1.terminal'
        path.write_text(json.dumps(json.loads(path.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_launches SET blocked=1, problem='manual_inspection', recoveries=3")
        rejected = self.command('ltc-cook', 'app', '1')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(self.sql('SELECT generation,blocked FROM cook_launches'), [(1, 1)])
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_launches SET problem='recovery_budget_exhausted', deadline=0")
        retry = self.command('ltc-cook', 'app', '1')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout)['herdr']['address'], 't1g2')
        self.assertEqual(self.sql('SELECT note,chef FROM cook_launch_decisions'), [])
        self.assertEqual(self.sql('SELECT generation,state FROM cook_start_attempts'), [(1, 'refused_unstarted')])

    def test_replacement_rejects_spoofed_chef_and_changed_route(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())},
                       capture_output=True, text=True, timeout=15)
        path = self.root / 't1.terminal'
        path.write_text(json.dumps(json.loads(path.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        chef = json.loads(self.env['TEST_CHEF'])
        for pid in (None, 1):
            spoof = dict(chef)
            spoof['pid'] = pid
            result = self.command('ltc-cook', 'app', '1', env=self.env | {'TEST_CHEF': json.dumps(spoof)})
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.sql('SELECT generation FROM cook_launches'), [(1,)])
        for option in (('--model', 'gpt-other'), ('--role', 'reviewer'), ('--profile', 'different')):
            result = self.command('ltc-cook', 'app', '1', *option, '--recovery-note', 'Review retry')
            self.assertNotEqual(result.returncode, 0, option)
            self.assertFalse((self.root / 't1g2.terminal').exists())
        result = self.command('ltc-cook', 'app', '1', '--recovery-note', 'Review retry')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['herdr']['address'], 't1g2')

    def test_replacement_rebinds_brief_after_unsubmitted_failure(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())},
                       capture_output=True, text=True, timeout=15)
        path = self.root / 't1.terminal'
        path.write_text(json.dumps(json.loads(path.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        self.command('ltc-db', 'task', 'update', '1', '--intent', 'Brief B')
        failed = self.command('ltc-cook', 'app', '1', env=self.env | {'GIT_FAULT': 'rebind-at-launch'})
        self.assertNotEqual(failed.returncode, 0)
        self.assertIsNone(self.sql('SELECT terminal_intent_at FROM cook_launches')[0][0])
        self.assertFalse((self.root / 't1g2.terminal').exists())
        bind_chef(self.env, 'sp')
        self.command('ltc-db', 'task', 'update', '1', '--intent', 'Brief C')
        retry = self.command('ltc-cook', 'app', '1', '--recovery-note', 'Reviewed updated brief')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn('Brief C', json.loads((self.root / 'launch-argv').read_text())[-1])
        self.assertEqual(self.sql('SELECT generation,state FROM cook_start_attempts'), [(1, 'refused_unstarted')])

    def test_replacement_updates_short_brief_and_measurement_history(self):
        for variant, extra in (('baseline', ()), ('candidate', ('--short-prompts',))):
            result = self.command('ltc-pilot', 'fingerprint', '--harness', 'codex', '--role', 'generic', *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            hashes = json.loads(result.stdout)
            arm = self.command('ltc-pilot', 'arm', 'app', '--experiment', 'prompt', '--variant', variant,
                               '--harness', 'codex', '--role', 'generic', '--fingerprint-version', str(hashes['fingerprint_version']),
                               '--prompt-hash', hashes['prompt_hash'], '--routing-hash', hashes['routing_hash'])
            self.assertEqual(arm.returncode, 0, arm.stderr)
        enrolled = self.command('ltc-pilot', 'enroll', 'app', '1', '--experiment', 'prompt', '--variant', 'candidate',
                                '--class', 'routine', '--profile', 'routine')
        self.assertEqual(enrolled.returncode, 0, enrolled.stderr)
        launched = self.command('ltc-cook', 'app', '1', '--short-prompts', '--profile', 'routine')
        self.assertEqual(launched.returncode, 0, launched.stderr)
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())},
                       capture_output=True, text=True, timeout=15)
        path = self.root / 't1.terminal'
        path.write_text(json.dumps(json.loads(path.read_text()) | {'state': 'finished'}))
        (self.root / 'codex').symlink_to('/usr/bin/false')
        old_brief = self.sql('SELECT brief_hash FROM short_prompt_runs')[0][0]
        old_bytes = self.sql('SELECT argv_prompt_bytes FROM pilot_launch_receipts')[0][0]
        self.command('ltc-db', 'task', 'update', '1', '--intent', 'Updated short task')
        retry = self.command('ltc-cook', 'app', '1', '--short-prompts', '--profile', 'routine')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sql('SELECT brief_hash,argv_prompt_bytes FROM cook_start_attempts'), [(old_brief, old_bytes)])
        self.assertNotEqual(self.sql('SELECT brief_hash FROM short_prompt_runs')[0][0], old_brief)
        prompt = json.loads((self.root / 'launch-argv').read_text())[-1]
        self.assertEqual(self.sql('SELECT argv_prompt_bytes FROM pilot_launch_receipts')[0][0], len(prompt.encode()))
        delivery = json.loads(retry.stdout)['launch']['delivery']
        ack = self.command('ltc-launch-ack', '--db', str(self.db), delivery, cwd=self.tree(),
                           env=self.env | {'HC_TERMINAL_ID': 't1g2'})
        self.assertEqual(ack.returncode, 0, ack.stderr)
        replacement = self.root / 't1g2.terminal'
        replacement.write_text(json.dumps(json.loads(replacement.read_text()) | {'state': 'finished', 'cwd': str(self.tree())}))
        resumed = self.command('ltc-resume', '1')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn('Brief since previous launch: unchanged', json.loads((self.root / 'launch-argv').read_text())[-1])

    def test_unstarted_retry_refuses_live_missing_or_changed_terminal(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid())}
        subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        (self.root / 'codex').symlink_to('/usr/bin/false')
        path = self.root / 't1.terminal'
        original = json.loads(path.read_text())
        for change in ('live', 'changed', 'missing'):
            terminal = json.loads(json.dumps(original))
            terminal['state'] = 'finished' if change != 'live' else 'live'
            if change == 'changed':
                terminal['labels']['ltc.delivery'] = 'wrong'
            if change == 'missing':
                path.unlink()
            else:
                path.write_text(json.dumps(terminal))
            rejected = self.command('ltc-cook', 'app', '1')
            self.assertNotEqual(rejected.returncode, 0, change)
            self.assertEqual(self.sql('SELECT generation FROM cook_launches'), [(1,)])
            self.assertFalse((self.root / 't1g2.terminal').exists())
        path.write_text(json.dumps(original | {'state': 'finished'}))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_launches SET blocked=1, problem='manual_inspection'")
        rejected = self.command('ltc-cook', 'app', '1')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(self.sql('SELECT generation FROM cook_launches'), [(1,)])

    def test_passive_start_cannot_record_against_new_generation(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid()),
                          'HC_CHANGE_GENERATION': '1'}
        result = subprocess.run(command, cwd=self.tree(), env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.sql('SELECT generation FROM cook_launches'), [(2,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_start_attempts'), [(0,)])

    def test_passive_start_crash_after_claim_remains_ambiguous(self):
        self.cook()
        command = json.loads((self.root / 'passive-argv').read_text())
        env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_TERMINAL_PID': str(os.getpid()),
                          'HC_PAUSE_AFTER_CLAIM': '1'}
        with subprocess.Popen(command, cwd=self.tree(), env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as child:
            try:
                self.poll_for(self.root / 'spawn-phase')
                child.kill()
            finally:
                (self.root / 'release').touch()
                child.communicate(timeout=15)
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('spawning',)])
        terminal_path = self.root / 't1.terminal'
        terminal = json.loads(terminal_path.read_text())
        terminal['state'] = 'finished'
        terminal_path.write_text(json.dumps(terminal))
        retried = self.command('ltc-cook', 'app', '1')
        self.assertNotEqual(retried.returncode, 0)
        self.assertFalse((self.root / 't1g2.terminal').exists())
        self.assertEqual(self.sql('SELECT generation FROM cook_launches'), [(1,)])

    def test_passive_migration_rejects_changed_mail_after_launcher_death(self):
        self.prepare_space_migration()
        (self.root / 'codex').unlink()
        self.script('codex', """import os
from pathlib import Path
Path(os.environ['FIXTURE'], 'harness-started').touch()
""")
        with subprocess.Popen([BIN / 'ltc-resume', '1'], env=self.env | {'HC_FAULT': 'pause'},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as parent:
            try:
                self.poll_for(self.root / 't2.terminal')
                parent.kill()
                (self.root / 'release').touch()
                parent.communicate(timeout=15)
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.communicate(timeout=15)
        command = json.loads((self.root / 'passive-argv').read_text())
        mailbox = self.db.with_name(self.db.name + '.mail') / 'messages.sqlite'
        with sqlite3.connect(mailbox) as conn:
            conn.execute("""INSERT INTO messages(id,sender,recipient,request_key,kind,body,queued_at)
                VALUES ('new-message','cook:1','chef:1','after-review','information','changed',1)""")
        result = subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't2', 'HC_TERMINAL_PID': str(os.getpid())},
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        self.assertEqual(self.sql('SELECT run_id,terminal,state FROM cook_start_attempts'),
                         [(2, 't2', 'refused_unstarted')])
        old = self.root / 't2.terminal'
        terminal = json.loads(old.read_text())
        terminal['state'] = 'finished'
        old.write_text(json.dumps(terminal))
        stale = self.command('ltc-resume', '1')
        self.assertNotEqual(stale.returncode, 0)
        self.assertEqual(self.sql('SELECT generation FROM cook_launches WHERE run_id=2'), [(2,)])
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        data = json.loads(page.stdout)
        while not data['complete']:
            page = self.command('ltc-resume', '--review-page', str(data['next_offset']), '1')
            self.assertEqual(page.returncode, 0, page.stderr)
            data = json.loads(page.stdout)
        confirmed = self.command('ltc-resume', '--confirm-review', data['fingerprint'], '1')
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        old_hash = self.sql('SELECT request_hash FROM cook_launches WHERE run_id=2')[0][0]
        self.assertEqual(self.command('ltc-db', 'task', 'update', '1', '--intent', 'Updated migration brief').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_launches SET blocked=1, problem='manual_inspection', recoveries=3 WHERE run_id=2")
        rejected = self.command('ltc-resume', '1')
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(self.sql('SELECT generation,blocked FROM cook_launches WHERE run_id=2'), [(2, 1)])
        start_terminal = ltc_launch.Launch.start_terminal
        def change_review(launch, command):
            with sqlite3.connect(mailbox) as conn:
                conn.execute("""INSERT INTO messages(id,sender,recipient,request_key,kind,body,queued_at)
                    VALUES ('second-message','cook:1','chef:1','after-second-review','information','changed again',2)""")
            return start_terminal(launch, command)
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(sys, 'argv', ['ltc-resume', '1', '--recovery-note', 'Reviewed migration refusal']), \
                patch.object(ltc_launch.Launch, 'start_terminal', change_review), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ltc_resume.main(), 1)
        self.assertIsNone(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE run_id=2')[0][0])
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        data = json.loads(page.stdout)
        while not data['complete']:
            page = self.command('ltc-resume', '--review-page', str(data['next_offset']), '1')
            self.assertEqual(page.returncode, 0, page.stderr)
            data = json.loads(page.stdout)
        confirmed = self.command('ltc-resume', '--confirm-review', data['fingerprint'], '1')
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        resumed = self.command('ltc-resume', '1', '--recovery-note', 'Reviewed updated mail')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.sql('SELECT note,chef FROM cook_launch_decisions'),
                         [('Reviewed migration refusal', 'chef'), ('Reviewed updated mail', 'chef')])
        self.assertEqual(json.loads(resumed.stdout)['herdr']['address'], 't2g3')
        self.assertEqual(self.sql('SELECT request_hash FROM cook_start_attempts WHERE run_id=2'), [(old_hash,)])
        self.assertNotEqual(self.sql('SELECT request_hash FROM cook_launches WHERE run_id=2')[0][0], old_hash)
        self.assertIn('Updated migration brief', json.loads((self.root / 'launch-argv').read_text())[-1])
        self.assertTrue(old.exists())
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(2,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_space_migrations'), [(1,)])
        replacement = json.loads((self.root / 'passive-argv').read_text())
        started = subprocess.run(replacement, cwd=self.tree(),
                                 env=self.env | {'HC_TERMINAL_ID': 't2g3', 'HC_TERMINAL_PID': str(os.getpid())},
                                 capture_output=True, text=True, timeout=15)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertTrue((self.root / 'harness-started').exists())

    def test_passive_migration_starts_after_valid_review(self):
        self.prepare_space_migration()
        resumed = self.command('ltc-resume', '1')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        self.script('codex', """import os
from pathlib import Path
Path(os.environ['FIXTURE'], 'harness-started').touch()
""")
        result = subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't2', 'HC_TERMINAL_PID': str(os.getpid())},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'harness-started').exists())

    def test_passive_resume_rechecks_previous_terminal(self):
        self.cook()
        path = self.root / 't1.terminal'
        terminal = json.loads(path.read_text())
        path.write_text(json.dumps({**terminal, 'state': 'finished'}))
        resumed = self.command('ltc-resume', '1')
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        command = json.loads((self.root / 'passive-argv').read_text())
        (self.root / 'codex').unlink()
        self.script('codex', """import os
from pathlib import Path
Path(os.environ['FIXTURE'], 'harness-started').touch()
""")
        path.write_text(json.dumps({**terminal, 'state': 'live'}))
        stale = subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't2', 'HC_TERMINAL_PID': str(os.getpid())},
                               capture_output=True, text=True, timeout=15)
        self.assertNotEqual(stale.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())
        self.assertEqual(self.sql('SELECT state FROM cook_start_attempts'), [('refused_unstarted',)])
        path.write_text(json.dumps({**terminal, 'state': 'finished'}))
        valid = subprocess.run(command, cwd=self.tree(), env=self.env | {'HC_TERMINAL_ID': 't2', 'HC_TERMINAL_PID': str(os.getpid())},
                               capture_output=True, text=True, timeout=15)
        self.assertNotEqual(valid.returncode, 0)
        self.assertFalse((self.root / 'harness-started').exists())

    def test_resume_retry_holds_binding_through_herdr_request(self):
        self.prepare_space_migration()
        self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'resume-crash'})
        result = self.command('ltc-resume', '1', env=self.env | {'HC_CHECK_BIND_LOCK': '1'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'binding-locked').exists())
        self.assertTrue((self.root / 'mail-locked').exists())
        self.assertEqual(self.sql('SELECT chef FROM watch_targets'), [('chef',)])

    def test_pre_request_failures_clear_intent(self):
        for failure in ('binding', 'scope', 'lock'):
            with self.subTest(failure=failure):
                if failure != 'binding':
                    self.tearDown()
                    self.doCleanups()
                    self.setUp()
                self.prepare_space_migration()
                save = ltc_launch.Launch.save

                class LockedOnce:
                    def __init__(self, conn):
                        self.conn = conn
                        self.failed = False

                    def execute(self, sql, *args):
                        if sql == 'BEGIN IMMEDIATE' and not self.failed:
                            self.failed = True
                            raise sqlite3.OperationalError('database is locked')
                        return self.conn.execute(sql, *args)

                    def __getattr__(self, name):
                        return getattr(self.conn, name)

                def inject(launch, **fields):
                    save(launch, **fields)
                    if fields.get('stage') == 'terminal_requested':
                        if failure == 'lock':
                            launch.conn = LockedOnce(launch.conn)
                        else:
                            with sqlite3.connect(self.db) as conn:
                                if failure == 'binding':
                                    conn.execute("UPDATE watch_targets SET chef='other'")
                                else:
                                    conn.execute("UPDATE tasks SET status='done' WHERE id=1")

                with patch.dict(os.environ, self.env, clear=True), \
                        patch.object(sys, 'argv', ['ltc-resume', '1']), \
                        patch.object(ltc_launch.Launch, 'save', inject), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(ltc_resume.main(), 1)
                self.assertEqual(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE run_id=2'), [(None,)])
                self.assertFalse((self.root / '2.called').exists())
                with sqlite3.connect(self.db) as conn:
                    conn.execute("UPDATE watch_targets SET chef='chef'")
                    conn.execute("UPDATE tasks SET status='todo' WHERE id=1")
                    conn.execute("UPDATE cook_launches SET blocked=0,next_attempt=NULL WHERE run_id=2")
                retry = self.command('ltc-resume', '1')
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertTrue((self.root / '2.called').exists())

    def test_crash_after_preparation_recovers_without_duplicate(self):
        self.prepare_space_migration()
        save = ltc_launch.Launch.save

        def crash(launch, **fields):
            save(launch, **fields)
            if fields.get('stage') == 'terminal_requested':
                raise SystemExit(91)

        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(sys, 'argv', ['ltc-resume', '1']), \
                patch.object(ltc_launch.Launch, 'save', crash):
            with self.assertRaises(SystemExit):
                ltc_resume.main()
        self.assertIsNotNone(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE run_id=2')[0][0])
        self.assertFalse((self.root / '2.called').exists())
        retry = self.command('ltc-resume', '1')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((self.root / '2.called').exists())

    def test_lock_outlasts_guard_and_cleanup_but_retry_recovers(self):
        self.prepare_space_migration()
        save = ltc_launch.Launch.save

        class LockedTwice:
            def __init__(self, conn):
                self.conn = conn
                self.remaining = 2

            def execute(self, sql, *args):
                if sql == 'BEGIN IMMEDIATE' and self.remaining:
                    self.remaining -= 1
                    raise sqlite3.OperationalError('database is locked')
                return self.conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def lock_after_intent(launch, **fields):
            save(launch, **fields)
            if fields.get('stage') == 'terminal_requested':
                launch.conn = LockedTwice(launch.conn)

        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(sys, 'argv', ['ltc-resume', '1']), \
                patch.object(ltc_launch.Launch, 'save', lock_after_intent), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ltc_resume.main(), 1)
        self.assertIsNotNone(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE run_id=2')[0][0])
        self.assertFalse((self.root / '2.called').exists())
        retry = self.command('ltc-resume', '1')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((self.root / '2.called').exists())

    def test_missing_or_altered_prepared_receipt_refuses_retry(self):
        for damage in ('missing', 'altered'):
            with self.subTest(damage=damage):
                if damage == 'altered':
                    self.tearDown()
                    self.doCleanups()
                    self.setUp()
                self.prepare_space_migration()
                save = ltc_launch.Launch.save

                def crash(launch, **fields):
                    save(launch, **fields)
                    if fields.get('stage') == 'terminal_requested':
                        raise SystemExit(91)

                with patch.dict(os.environ, self.env, clear=True), \
                        patch.object(sys, 'argv', ['ltc-resume', '1']), \
                        patch.object(ltc_launch.Launch, 'save', crash):
                    with self.assertRaises(SystemExit):
                        ltc_resume.main()
                nonce = json.loads(self.sql('SELECT request_receipt FROM cook_launches WHERE run_id=2')[0][0])[0]
                delivery = self.sql('SELECT delivery FROM cook_launches WHERE run_id=2')[0][0]
                receipt = self.db.with_name(self.db.name + '.launch-locks') / ('request-' + delivery + '-' + nonce)
                if damage == 'missing':
                    receipt.unlink()
                else:
                    receipt.write_text('altered')
                retry = self.command('ltc-resume', '1')
                self.assertIn('terminal_absent_without_request_receipt', retry.stderr)
                self.assertFalse((self.root / '2.called').exists())

    def test_resume_uncertain_request_keeps_intent(self):
        self.prepare_space_migration()
        result = self.command('ltc-resume', '1', env=self.env | {'HC_FAULT': 'lost'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNotNone(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE run_id=2')[0][0])
        self.assertTrue((self.root / '2.called').exists())

    def test_resume_rejects_chef_rebinding_at_terminal_request(self):
        self.prepare_space_migration()
        result = self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'rebind-at-launch'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)['error'], 'chef_binding_changed')
        self.assertEqual(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE generation=2'), [(None,)])
        self.assertFalse((self.root / '2.called').exists())

    def test_resume_retry_rejects_chef_rebinding_at_terminal_request(self):
        self.prepare_space_migration()
        self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'resume-crash'})
        result = self.command('ltc-resume', '1', env=self.env | {'GIT_FAULT': 'rebind-at-launch'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)['error'], 'chef_binding_changed')
        self.assertEqual(self.sql('SELECT terminal_intent_at FROM cook_launches WHERE generation=2'), [(None,)])
        self.assertFalse((self.root / '2.called').exists())

    def test_space_migration_refuses_unfinished_review_or_feedback(self):
        self.prepare_space_migration()
        with sqlite3.connect(self.db) as conn:
            conn.executescript('''CREATE TABLE lavish_reviews(id TEXT PRIMARY KEY, phase TEXT);
                CREATE TABLE lavish_owners(review TEXT, run_id INTEGER);
                CREATE TABLE lavish_batches(review TEXT, ack_at TEXT);
                INSERT INTO lavish_reviews VALUES ('review', 'open');
                INSERT INTO lavish_owners VALUES ('review', 1);''')
        args = ('ltc-resume', '1')
        self.assertIn('unfinished managed review', self.command(*args).stderr)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE lavish_reviews SET phase='ended'")
            conn.execute("INSERT INTO lavish_batches VALUES ('review', NULL)")
        self.assertIn('unacknowledged review feedback', self.command(*args).stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_space_migration_refuses_unfinished_cleanup_intent(self):
        self.prepare_space_migration()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE cleanup_intents(operation TEXT, run_id INTEGER)')
            conn.execute("INSERT INTO cleanup_intents VALUES ('cleanup', 1)")
        result = self.command('ltc-resume', '1')
        self.assertIn('cleanup or close is unresolved', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertTrue(self.tree().exists())

    def test_space_migration_refuses_unfinished_finalization_intent(self):
        self.prepare_space_migration(review=False)
        with sqlite3.connect(self.db) as conn:
            conn.execute('''CREATE TABLE cook_finalizations(run_id INTEGER, terminal_intent_at TEXT,
                            removal_intent_at TEXT, cache_intent_at TEXT)''')
            conn.execute("INSERT INTO cook_finalizations VALUES (1, NULL, 'prepared', NULL)")
        page = self.command('ltc-resume', '--review-page', '0', '1')
        self.assertEqual(page.returncode, 0, page.stderr)
        data = json.loads(page.stdout)
        while not data['complete']:
            page = self.command('ltc-resume', '--review-page', str(data['next_offset']), '1')
            self.assertEqual(page.returncode, 0, page.stderr)
            data = json.loads(page.stdout)
        confirmation = self.command('ltc-resume', '--confirm-review', data['fingerprint'], '1')
        self.assertEqual(confirmation.returncode, 0, confirmation.stderr)
        result = self.command('ltc-resume', '1')
        self.assertIn('finalization is closing resources', result.stderr)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertTrue(self.tree().exists())

    def test_migrated_lineage_is_verified_for_reports_and_finalization(self):
        self.prepare_space_migration()
        result = self.command('ltc-resume', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        delivery = json.loads(result.stdout)['launch']['delivery']
        ack = self.command('ltc-launch-ack', '--db', str(self.db), delivery, cwd=self.tree(),
                           env=self.env | {'HC_TERMINAL_ID': 't2'})
        self.assertEqual(ack.returncode, 0, ack.stderr)
        with sqlite3.connect(self.db) as conn:
            conn.row_factory = sqlite3.Row
            owner = get_run(conn, 2)
            self.assertEqual(report_ancestors(conn, 1), {1})
            identity = managed_identity(conn, owner, str(self.project))
            self.assertEqual([e['run']['id'] for e in identity['terminals']], [1, 2])
            self.assertEqual(terminal_run(conn, identity['terminals'][0], owner)['id'], 1)
            conn.execute("UPDATE cook_space_migrations SET old_space='forged'")
            self.assertEqual(report_ancestors(conn, 1), set())
            with self.assertRaisesRegex(ValueError, 'migration receipt'):
                managed_identity(conn, owner, str(self.project))

    def usage_env(self):
        return dict(PYTHONPATH=str(USAGE_BIN),
                    CODEX_HOME=str(self.root / 'codex-data'),
                    CLAUDE_CONFIG_DIR=str(self.root / 'claude-data'))

    def usage_hooks(self, harness, *, disabled=False):
        passive = self.root / 'passive-argv'
        if passive.exists():
            command = json.loads(passive.read_text())
            run_id = int(command[3])
            worktree, address = self.sql('SELECT worktree,terminal FROM cook_runs WHERE id=?', run_id)[0]
            executable = self.root / harness
            executable.unlink()
            self.script(harness, """import json, os, sys
from pathlib import Path
Path(os.environ['FIXTURE'], 'launch-argv').write_text(json.dumps(sys.argv))
""")
            env = self.env | self.usage_env() | {'HC_TERMINAL_ID': address,
                                                  'HC_TERMINAL_PID': str(os.getpid())}
            if disabled:
                env['LTC_USAGE_PROVENANCE'] = '0'
            result = subprocess.run(command, cwd=worktree, env=env, text=True,
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            passive.unlink()
        argv = json.loads((self.root / 'launch-argv').read_text())
        if harness == 'claude':
            hooks = json.loads(argv[argv.index('--settings') + 1])['hooks']
            return {event: [hook['command'] for group in groups for hook in group['hooks']]
                    for event, groups in hooks.items()}
        result = {}
        for arg in argv:
            if arg.startswith('hooks.'):
                event, _, config = arg[6:].partition('=')
                # Inline TOML uses JSON string literals for the hook commands.
                matches = re.findall(r'\bcommand=("(?:[^"\\]|\\.)*")', config)
                result[event] = list(map(json.loads, matches))
        return result

    def usage_event(self, hooks, run, event, session, path, **fields):
        command = next(command for command in hooks[event] if 'ltc_usage_provenance.py' in command)
        root = run['worktree']
        data = dict(hook_event_name=event, session_id=session, transcript_path=str(path), cwd=root, **fields)
        result = subprocess.run(shlex.split(command), input=json.dumps(data), text=True,
                                capture_output=True, cwd=root, timeout=10,
                                env=self.env | self.usage_env() | {'HC_TERMINAL_ID': run['herdr']['address']})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))

    def usage_copy(self):
        # Exercise additive migration on a copy of the fixture's existing registry.
        snapshot = self.root / 'before-usage.sqlite'
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(snapshot)) as copy:
            source.backup(copy)
        original = self.db
        self.db = snapshot
        self.env['LTC_DB'] = str(snapshot)
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'usage_%'"), [])
        return original

    @staticmethod
    def append_rows(path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as out:
            for row in rows:
                out.write(json.dumps(row) + '\n')

    def close_for_resume(self, run):
        path = self.root / (run['herdr']['address'] + '.terminal')
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, 'state': 'finished'}))

    def usage_totals(self):
        result = subprocess.run([sys.executable, '-c', """
import json, sys
from ltc_usage import UsageIndex
print(json.dumps(UsageIndex(ttl=0, attribution_db=sys.argv[1]).snapshot()))
""", str(self.db)], text=True, capture_output=True, check=True, timeout=10,
                                cwd=self.root, env=self.env | self.usage_env())
        self.assertNotIn('synthetic-private-content', result.stdout)
        data = json.loads(result.stdout)
        grouped = defaultdict(Counter)
        components = ('fresh', 'read', 'write', 'output', 'reasoning')
        for row in data['attribution']['rows']:
            grouped[row['day'], row['harness'], row['model']].update({key: row[key] for key in components})
        self.assertEqual(
            grouped, {(r['day'], r['harness'], r['model']): Counter({k: r[k] for k in components})
                      for r in data['rows']})
        return data['attribution']['rows']

    @unittest.skipUnless(HAS_USAGE, 'requires the #97 adapter and UsageIndex')
    def test_usage_codex_start_parallel_replay_fork_and_recovery(self):
        self.assertEqual(self.command('ltc-db', 'task', 'add', 'app', 'Second task').returncode, 0)
        original = self.usage_copy()
        code, run = self.cook('1', **self.usage_env())
        self.assertEqual(code, 0, run)
        hooks = self.usage_hooks('codex')
        root = self.root / 'codex-data' / 'sessions'
        path = root / 'rollout-test-thread-one.jsonl'
        sid = 'thread-one'
        self.append_rows(path, {'type': 'session_meta', 'payload': {'id': sid}})
        self.usage_event(hooks, run, 'SessionStart', sid, path, source='startup')
        self.usage_event(hooks, run, 'SessionStart', sid, path, source='startup')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_provenance_v1'), [(1,)])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='usage_attribution_v1'"), [])

        def counter(thread, turn, response, stamp):
            return {'type': 'token_usage_record', 'timestamp': stamp.isoformat(), 'payload': {
                'thread_id': thread, 'response_id': response, 'turn_id': turn, 'model': 'gpt-6.2-sol',
                'usage': {'input_tokens': 6, 'cached_input_tokens': 1, 'output_tokens': 3},
                'fixture': 'synthetic-private-content'}}

        now = datetime.now(timezone.utc)
        parent = counter(sid, 'turn-one', 'response-one', now)
        other = counter(sid, 'turn-separate', 'response-separate', now + timedelta(seconds=1))
        no_owner = counter(sid, 'turn-one', 'missing-owner', now + timedelta(seconds=2))
        del no_owner['payload']['thread_id']
        self.append_rows(path, parent, other, no_owner)
        with ThreadPoolExecutor(max_workers=4) as threads:
            list(threads.map(lambda _: self.usage_event(hooks, run, 'Stop', sid, path, turn_id='turn-one'),
                             range(4)))
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1'), [(1,)])
        self.usage_event(hooks, run, 'Stop', sid, path)  # Missing native turn ID.
        self.usage_event(hooks, run, 'Stop', sid, path, turn_id='turn-separate', agent_id='subagent')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1'), [(1,)])

        child = 'thread-fork'
        fork = root / 'rollout-test-thread-fork.jsonl'
        self.append_rows(fork, {'type': 'session_meta', 'payload': {'id': child, 'forked_from_id': sid}}, parent)
        self.usage_event(hooks, run, 'SessionEnd', sid, path)
        self.usage_event(hooks, run, 'SessionStart', child, fork, source='fork')
        fresh = counter(child, 'turn-fork', 'response-fork', datetime.now(timezone.utc))
        self.append_rows(fork, fresh)
        self.usage_event(hooks, run, 'Stop', child, fork, turn_id='turn-one')
        self.usage_event(hooks, run, 'Stop', child, fork, turn_id='turn-fork')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1'), [(2,)])
        self.assertEqual(self.sql('SELECT count(*) FROM usage_provenance_v1 WHERE predecessor IS NOT NULL'), [(1,)])

        code, parallel = self.cook('2', **self.usage_env())
        self.assertEqual(code, 0, parallel)
        parallel_hooks = self.usage_hooks('codex')
        unrelated = 'thread-unrelated'
        other_path = root / 'rollout-test-thread-unrelated.jsonl'
        self.append_rows(other_path, {'type': 'session_meta', 'payload': {'id': unrelated}})
        self.usage_event(parallel_hooks, parallel, 'SessionStart', unrelated, other_path, source='startup')
        self.usage_event(hooks, run, 'Stop', unrelated, other_path, turn_id='turn-one')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1'), [(2,)])

        self.close_for_resume(run)
        recovered = self.command('ltc-resume', str(run['run_id']), env=self.env | self.usage_env())
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        successor = json.loads(recovered.stdout)
        restarted = 'thread-restarted'
        restarted_path = root / 'rollout-test-thread-restarted.jsonl'
        restarted_hooks = self.usage_hooks('codex')
        self.assertEqual(restarted_hooks, hooks)  # Restart does not change the native hook trust hash.
        self.append_rows(restarted_path, {'type': 'session_meta', 'payload': {'id': restarted}})
        self.usage_event(restarted_hooks, successor, 'SessionStart', restarted, restarted_path, source='startup')
        self.append_rows(restarted_path, counter(restarted, 'turn-new', 'response-new', datetime.now(timezone.utc)))
        self.usage_event(restarted_hooks, successor, 'Stop', restarted, restarted_path, turn_id='turn-new')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1 WHERE predecessor IS NOT NULL'), [(2,)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM tasks'), [(2,)])
        with closing(sqlite3.connect(original)) as old:
            self.assertEqual(old.execute("SELECT name FROM sqlite_master WHERE name LIKE 'usage_%'").fetchall(), [])
        rows = self.usage_totals()
        self.assertEqual(sum(row['observations'] for row in rows if row['project_id'] == 1), 3)
        self.assertEqual(sum(row['observations'] for row in rows if row['project_id'] is None), 2)
        self.assertNotIn(b'synthetic-private-content', self.db.read_bytes())

    @unittest.skipUnless(HAS_USAGE, 'requires the #97 adapter and UsageIndex')
    def test_usage_claude_native_resume_and_unproven_observations(self):
        self.script('claude', 'pass\n')
        code, run = self.cook('1', '--harness', 'claude', **self.usage_env())
        self.assertEqual(code, 0, run)
        hooks = self.usage_hooks('claude')
        session = run['claude_session_id']
        transcript = self.root / 'claude-data' / 'projects' / 'worktree' / (session + '.jsonl')
        root = run['worktree']
        self.append_rows(transcript, {'type': 'user', 'sessionId': session, 'cwd': root,
                                      'message': 'synthetic-private-content'})
        self.usage_event(hooks, run, 'SessionStart', session, transcript, source='startup')

        def response(message, tool, stamp):
            return dict(type='assistant', sessionId=session, timestamp=stamp.isoformat(),
                        requestId='request-' + message, message=dict(
                            id=message, model='claude-opus-5-5', usage={'input_tokens': 7, 'output_tokens': 2},
                            content=[{'type': 'tool_use', 'id': tool, 'input': 'synthetic-private-content'}]))

        first = response('message-first', 'tool-one', datetime.now(timezone.utc))
        self.usage_event(hooks, run, 'PostToolUse', session, transcript, tool_use_id='tool-one')
        self.usage_event(hooks, run, 'PostToolUse', session, transcript, tool_use_id='tool-one')
        self.assertEqual(self.sql('SELECT count(*) FROM usage_provenance_pending_v1'), [(1,)])
        self.append_rows(transcript, first, first)
        self.usage_event(hooks, run, 'Stop', session, transcript)
        self.assertEqual(self.sql('SELECT count(*) FROM usage_provenance_pending_v1'), [(0,)])
        self.close_for_resume(run)
        resumed = self.command('ltc-resume', str(run['run_id']), env=self.env | self.usage_env())
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        successor = json.loads(resumed.stdout)
        self.assertEqual(successor['claude_session_id'], session)
        hooks = self.usage_hooks('claude')
        self.usage_event(hooks, successor, 'SessionStart', session, transcript, source='resume')
        self.usage_event(hooks, successor, 'PostToolUse', session, transcript, tool_use_id='tool-one')
        now = datetime.now(timezone.utc)
        self.append_rows(transcript, response('message-new', 'tool-new', now),
                         response('message-shared', 'tool-foreign', now + timedelta(seconds=1)),
                         response('message-moved', 'tool-moved', now + timedelta(seconds=2)),
                         response('message-moved', 'tool-moved', now + timedelta(seconds=3)))
        self.usage_event(hooks, successor, 'PostToolUseFailure', session, transcript, tool_use_id='tool-new')
        self.usage_event(hooks, successor, 'PostToolUse', session, transcript, tool_use_id='tool-moved')
        self.usage_event(hooks, successor, 'PostToolUse', session, transcript)
        self.usage_event(hooks, successor, 'SessionEnd', session, transcript)
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1'), [(2,)])
        self.assertEqual(self.sql('SELECT count(*) FROM usage_provenance_pending_v1'), [(0,)])
        self.assertEqual(self.sql('SELECT count(*) FROM usage_attribution_v1 WHERE predecessor IS NOT NULL'), [(1,)])
        self.assertEqual(self.sql('SELECT COUNT(DISTINCT session), COUNT(DISTINCT generation) FROM usage_attribution_v1'),
                         [(1, 2)])
        rows = self.usage_totals()
        self.assertEqual(sum(row['observations'] for row in rows if row['project_id'] == 1), 2)
        self.assertEqual(sum(row['observations'] for row in rows if row['project_id'] is None), 2)

    @unittest.skipUnless(HAS_USAGE, 'requires the #97 adapter and UsageIndex')
    def test_usage_can_be_disabled_for_a_new_cook(self):
        code, run = self.cook('1', **(self.usage_env() | {'LTC_USAGE_PROVENANCE': '0'}))
        self.assertEqual(code, 0, run)
        self.assertEqual(self.usage_hooks('codex', disabled=True), {})
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'usage_%'"), [])

    @unittest.skipUnless(HAS_USAGE, 'requires the #97 adapter and UsageIndex')
    def test_usage_chef_conflicting_project_receipts_leave_one_unassigned_observation(self):
        other = self.root / 'other'
        other.mkdir()
        subprocess.run([self.git, 'init', '-q', other], check=True)
        self.assertEqual(self.command('ltc-db', 'project', 'add', 'other', str(other),
                                      '--space', 'other-space').returncode, 0)
        self.script('herdr-app', """import json, os, sys
from pathlib import Path
if sys.argv[1:] == ['ls']:
    print(json.dumps({'spaces': [{'id': 'sp'}, {'id': 'other-space'}]}))
else:
    Path(os.environ['FIXTURE'], 'launch-argv').write_text(sys.argv[sys.argv.index('--argv') + 1])
    print('{}')
""")
        session = 'thread-shared'
        path = self.root / 'codex-data' / 'sessions' / 'rollout-usage-thread-shared.jsonl'
        self.append_rows(path, {'type': 'session_meta', 'payload': {'id': session}})
        bindings = []
        for project, checkout, space, address in (
                ('app', self.project, 'sp', 'chef'), ('other', other, 'other-space', 'chef-other')):
            self.env['HC_TERMINAL_ID'] = address
            bind_chef(self.env, space)
            terminal = json.loads(self.env['TEST_CHEF'])
            self.env['TEST_CHEF'] = json.dumps({**terminal, 'identity': 'fixture-' + address, 'created_ms': 1})
            launched = self.command('ltc-chef', project, env=self.env | self.usage_env())
            self.assertEqual(launched.returncode, 0, launched.stderr)
            self.assertEqual(json.loads(launched.stdout)[0]['status'], 'started')
            hooks = self.usage_hooks('codex')
            self.assertEqual(len(hooks['SessionStart']), 2)
            if bindings:
                for event in ('SessionStart', 'Stop', 'SessionEnd'):
                    self.assertEqual(hooks[event][0], bindings[0][1][event][0])
            run = {'worktree': str(checkout), 'herdr': {'address': address}}
            self.usage_event(hooks, run, 'SessionStart', session, path, source='startup')
            bindings.append((run, hooks, self.env['TEST_CHEF']))

        self.append_rows(path, {'type': 'token_usage_record', 'timestamp': datetime.now(timezone.utc).isoformat(),
                                'payload': {'thread_id': session, 'turn_id': 'turn-shared',
                                            'response_id': 'response-shared', 'usage': {
                                                'input_tokens': 6, 'output_tokens': 3}}})
        for run, hooks, terminal in bindings:
            self.env['TEST_CHEF'] = terminal
            self.usage_event(hooks, run, 'Stop', session, path, turn_id='turn-shared')

        self.assertEqual(self.sql('SELECT DISTINCT project_id FROM usage_attribution_v1 ORDER BY project_id'),
                         [(1,), (2,)])
        rows = self.usage_totals()
        self.assertEqual([(row['project_id'], row['reason'], row['observations']) for row in rows],
                         [(None, 'conflicting_evidence', 1)])
        disabled = self.command('ltc-chef', 'other',
                                env=self.env | self.usage_env() | {'LTC_USAGE_PROVENANCE': '0'})
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        argv = json.loads((self.root / 'launch-argv').read_text())
        self.assertFalse(any('ltc_usage_provenance.py' in arg for arg in argv))
        self.assertIn('LTC_USAGE_PROVENANCE="0"', ' '.join(argv))

    def test_git_failure_before_add_safe_replay_and_foreign_path_blocked(self):
        self.assertEqual(self.cook(GIT_FAULT='before')[1]['error'], 'git_outcome_unknown')
        self.assertFalse(self.tree().exists())
        self.tree().mkdir()
        (self.tree() / 'user-data').write_text('preserve')
        code, blocked = self.cook()
        self.assertEqual((code, blocked['error'], blocked['launch']['blocked']), (1, 'partial_or_foreign_worktree', 1))
        self.assertEqual((self.tree() / 'user-data').read_text(), 'preserve')
        self.assertFalse(list(self.root.glob('*.called')))

    def test_git_failure_before_add_replays_with_original_base(self):
        self.assertEqual(self.cook(GIT_FAULT='before')[1]['error'], 'git_outcome_unknown')
        (self.project / 'tracked').write_text('new base')
        subprocess.run([self.git, '-C', self.project, '-c', 'user.name=Test', '-c',
                        'user.email=test@example.invalid', 'commit', '-qam', 'changed'], check=True)
        code, launched = self.cook()
        self.assertEqual((code, launched['run_id']), (0, 1))
        self.assertEqual((self.tree() / 'tracked').read_text(), 'base')
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])

    def test_busy_sqlite_cannot_allocate_until_the_writer_releases(self):
        with sqlite3.connect(self.db) as writer:
            writer.execute('BEGIN IMMEDIATE')
            with subprocess.Popen([BIN / 'ltc-cook', 'app', '1'], env=self.env, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    time.sleep(.25)
                    self.assertIsNone(child.poll())
                    self.assertFalse(self.tree().exists())
                    self.assertEqual(writer.execute('SELECT COUNT(*) FROM cook_runs').fetchone(), (0,))
                finally:
                    writer.rollback()
                    stdout, stderr = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout)['run_id'], 1)

    def test_rejected_role_has_redacted_receipt_and_explicit_route_is_pinned(self):
        refused = self.command('ltc-cook', 'app', '1', '--role', 'private-fixture-text')
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.sql('SELECT code FROM cook_launch_rejections'), [('role_unavailable',)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(0,)])
        code, launched = self.cook('1', '--model', 'gpt-6.2-sol', '--reasoning-effort', 'low',
                                   '--route-note', 'Fixture routing decision')
        self.assertEqual((code, launched['model'], launched['reasoning_effort']), (0, 'gpt-6.2-sol', 'low'))
        self.assertEqual(self.sql('SELECT route_note FROM cook_launches'), [('Fixture routing decision',)])

    def test_terminal_response_lost_uses_labels_and_cook_ack(self):
        self.assertEqual(self.cook(HC_FAULT='lost')[1]['error'], 'terminal_outcome_unknown')
        self.assertEqual(self.sql('SELECT terminal FROM cook_runs'), [(None,)])
        code, recovered = self.cook()
        self.assertEqual((code, recovered['herdr']['address'], recovered['launch']['stage']), (1, 't1', 'harness_ready'))
        delivery = recovered['launch']['delivery']
        # The Chef and a process outside the assigned worktree cannot supply the ACK.
        self.assertNotEqual(self.command('ltc-launch-ack', '--db', str(self.db), delivery, cwd=self.tree()).returncode, 0)
        result = self.command('ltc-launch-ack', '--db', str(self.db), delivery, cwd=self.tree(),
                              env=self.env | {'HC_TERMINAL_ID': 't1'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cook()[1]['launch']['stage'], 'acknowledged')
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertEqual(len(list(self.root.glob('*.called'))), 1)

    def test_failed_sqlite_receipt_can_be_recovered_without_replaying_terminal(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute('''CREATE TRIGGER reject_receipt BEFORE UPDATE OF terminal ON cook_runs
                BEGIN SELECT RAISE(ABORT, 'test receipt failure'); END''')
        code, failed = self.cook()
        self.assertEqual((code, failed['error']), (1, 'registry_update_failed'))
        self.assertEqual(self.sql('SELECT stage FROM cook_launches'), [('terminal_requested',)])
        self.sql('DROP TRIGGER reject_receipt')
        self.assertEqual(self.cook()[1]['herdr']['address'], 't1')
        self.assertEqual(len(list(self.root.glob('*.called'))), 1)

    def test_cook_ack_and_report_retry_after_herdr_core_lock_denial(self):
        code, pending = self.cook()
        self.assertEqual((code, pending['launch']['problem']), (0, 'brief_delivery_unknown'))
        delivery = pending['launch']['delivery']
        env = self.env | {'HC_TERMINAL_ID': 't1'}
        ack = ('ltc-launch-ack', '--db', str(self.db), delivery)
        report = ('ltc-report', '--outcome', 'Fixture report', '--validation', 'Verified in fixture')

        for mode in ('eperm', 'eperm', 'eacces', 'unavailable'):
            for command in (ack, report):
                with self.subTest(mode=mode, tool=command[0]):
                    result = self.command(*command, cwd=self.tree(), env=env | {'HC_GET_FAULT': mode})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('private fixture detail', result.stderr)
                    if mode == 'unavailable':
                        self.assertNotIn('using your harness approval flow', result.stderr)
                    else:
                        self.assertIn('insufficient permissions', result.stderr)
                        self.assertIn('using your harness approval flow', result.stderr)

        path = self.root / 't1.terminal'
        original = path.read_text()
        terminal = json.loads(original)
        terminal['labels']['ltc.generation'] = '2'
        path.write_text(json.dumps(terminal))
        for command in (ack, report):
            self.assertNotEqual(self.command(*command, cwd=self.tree(), env=env).returncode, 0)
        self.assertEqual(self.sql('SELECT ack_at FROM cook_launches'), [(None,)])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='cook_reports'"), [])

        path.write_text(original)
        for command in (ack, report, ack, report):
            result = self.command(*command, cwd=self.tree(), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sql('SELECT stage FROM cook_launches'), [('acknowledged',)])
        self.assertEqual(self.sql('SELECT run_id, outcome FROM cook_reports'), [(1, 'Fixture report')])
        self.assertEqual(len(list(self.root.glob('*.called'))), 1)

    def test_ambiguous_absence_has_durable_budget_and_manual_decision(self):
        self.cook(HC_FAULT='absent')
        for attempt in (1, 2, 3):
            self.sql('UPDATE cook_launches SET next_attempt=0')
            code, pending = self.cook()
            self.assertEqual((code, pending['launch']['recoveries']), (1, attempt))
            self.assertEqual(pending['error'], 'terminal_absent_without_request_receipt')
            if attempt == 1:
                self.assertEqual(self.cook()[1]['error'], 'recovery_backoff')
        self.assertTrue(self.cook()[1]['launch']['blocked'])
        self.assertEqual(self.cook('1', '--recovery-note', 'Check again after core recovery')[1]['launch']['recoveries'], 3)
        self.assertEqual(self.sql('SELECT note,chef FROM cook_launch_decisions'), [('Check again after core recovery', 'chef')])
        self.assertEqual(len(list(self.root.glob('*.called'))), 1)
        self.assertTrue(self.tree().is_dir())

    def test_terminal_identity_conflict_is_immediately_blocked(self):
        self.cook(HC_FAULT='lost')
        path = self.root / 't1.terminal'
        terminal = json.loads(path.read_text())
        terminal['labels']['ltc.generation'] = '2'
        path.write_text(json.dumps(terminal))
        code, blocked = self.cook()
        self.assertEqual((code, blocked['error'], blocked['launch']['blocked']), (1, 'terminal_identity_conflict', 1))
        self.assertEqual(self.sql('SELECT terminal FROM cook_runs'), [(None,)])

    def test_successful_provider_receipt_is_distinct_from_cook_ack(self):
        code, launch = self.cook(HC_FAULT='sent')
        self.assertEqual((code, launch['launch']['stage'], launch['launch']['ack_at']), (0, 'delivered', None))
        self.assertIsNotNone(launch['launch']['harness_at'])
        self.assertIsNotNone(launch['launch']['delivery_at'])
        self.assertEqual(self.cook()[1]['error'], 'cook_ack_pending')


if __name__ == '__main__':
    unittest.main()
