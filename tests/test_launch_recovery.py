import json
import os
from pathlib import Path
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
        (self.root / 'codex').symlink_to('/usr/bin/false')
        self.script('git', """import os, signal, sqlite3, subprocess, sys
argv = [os.environ['REAL_GIT'], *sys.argv[1:]]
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
if cmd == 'get' and args == ['chef']:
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
    print((root / (args[0] + '.terminal')).read_text())
elif cmd == 'ls':
    filters = dict(args[i+1].split('=', 1) for i, flag in enumerate(args) if flag == '--label')
    terminals = [json.loads(path.read_text()) for path in root.glob('*.terminal')]
    # Herdr's list response omits the labels returned by get.
    print(json.dumps({'terminals': [{'address': t['address']} for t in terminals
                                    if filters.items() <= t['labels'].items()]}))
else:
    assert cmd == 'run', args
    flags = args[:args.index('--')]
    labels = dict(flags[i+1].split('=', 1) for i, value in enumerate(flags) if value == '--label')
    run = labels['ltc.run']
    (root / (run + '.called')).touch(exist_ok=False)
    mode = os.environ.get('HC_FAULT')
    if mode == 'absent':
        sys.exit(22)
    terminal = {'address': 't' + run, 'state': 'live', 'labels': labels, 'status': {'state': 'idle'}}
    if mode == 'sent':
        terminal['first_message'] = {'sent': True}
    path = root / ('t' + run + '.terminal')
    path.write_text(json.dumps(terminal))
    if mode == 'pause':
        for _ in range(200):
            if (root / 'release').exists():
                break
            time.sleep(.025)
    if mode == 'db':
        with sqlite3.connect(os.environ['LTC_DB']) as conn:
            conn.execute('''CREATE TRIGGER reject_receipt BEFORE UPDATE OF terminal ON cook_runs
                BEGIN SELECT RAISE(ABORT, 'test receipt failure'); END''')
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
                self.assertEqual(self.cook('2')[0], 0)
                code, duplicate = self.cook('1', 'alternate')
                self.assertEqual((code, duplicate['error'], duplicate['run_id']), (1, 'launch_in_progress', 1))
                self.assertFalse(self.tree('alternate').exists())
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
        code, failed = self.cook(HC_FAULT='db')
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
