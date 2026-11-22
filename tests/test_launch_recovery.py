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

from chef_fixture import bind_chef

BIN = Path(__file__).resolve().parents[1] / 'bin'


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
    if os.environ.get('ISOLATION_TEST'):
        (root / ('t' + run + '.command')).write_text(json.dumps(args[len(flags) + 1:]))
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

    def test_registered_isolated_launch_bridges_only_its_own_run(self):
        config = self.db.with_name(self.db.name + '.isolated-cooks.json')
        config.write_text(json.dumps({'image': 'sha256:' + 'a' * 64}))
        config.chmod(0o600)
        self.script('docker', """import json, os, runpy, sys, time
from pathlib import Path
argv = sys.argv[1:]
assert argv[0].startswith('--config=') and argv[1].startswith('--host=unix://')
assert argv[2] == 'run'
assert '--network=none' in argv and '--cap-drop=ALL' in argv
assert '--read-only' in argv and '--security-opt=no-new-privileges' in argv
assert '--pull=never' in argv and '--privileged' not in argv
mounts = [dict(item.split('=', 1) for item in argv[i+1].split(',') if '=' in item)
          for i, field in enumerate(argv) if field == '--mount']
assert len(mounts) == 4 and all(m['bind-recursive'] == 'disabled' for m in mounts)
channel = Path(next(m['source'] for m in mounts if m['target'] == '/ltc-channel'))
client = next(m['source'] for m in mounts if m['target'] == '/usr/local/bin/ltc-cook-bridge')
db = Path(os.environ['LTC_DB'])
assert all(Path(m['source']) != db and not db.is_relative_to(Path(m['source'])) for m in mounts)
assert 'ltc-cook-bridge ack' in argv[-1]
call = runpy.run_path(client)['call']
def request(operation, **kwargs):
    return call(operation, kwargs, channel=channel)
sentinel = Path(os.environ['FIXTURE'], 'bridge-private-' + channel.name)
sentinel.write_text('{"operation":"ack","arguments":{}}')
for marker, link in (('a', os.symlink), ('b', os.link)):
    (channel / ('request-' + marker * 32)).unlink(missing_ok=True)
    link(sentinel, channel / ('request-' + marker * 32))
    answer = channel / ('response-' + marker * 32)
    for _ in range(50):
        if answer.exists():
            break
        time.sleep(0.02)
    assert 'error' in json.loads(answer.read_text())
assert sentinel.read_text() == '{"operation":"ack","arguments":{}}'
for forbidden, fields in (('exec', {'argv': ['hc', 'ls']}), ('report', {'run_id': 2}),
                          ('send', {'recipient': 'chef:1', 'sender': 'cook:999'})):
    try:
        request(forbidden, **fields)
        raise AssertionError('host allowed an unapproved operation')
    except ValueError as error:
        assert str(error) == 'invalid_request', error
try:
    request('pending')
    raise AssertionError('mail before ACK')
except ValueError as error:
    assert str(error) == 'endpoint_unavailable', error
receipt = request('ack')
run = receipt['run_id']
assert receipt['acknowledged']
assert request('report', outcome='isolated', validation='verified bridge', review_url='')['run_id'] == run
if run == 1:
    Path(os.environ['FIXTURE'], 'guest-ready').touch()
    for _ in range(30):
        if request('pending'):
            break
        time.sleep(0.1)
    delivery = request('receive')
    assert delivery['body'] == 'Chef reply on the narrow channel'
    request('acknowledge', message_id=delivery['id'], receipt=delivery['receipt'])
recipient = 'chef:1' if run == 1 else 'cook:1'
request('send', recipient=recipient, request_key='from-' + str(run), kind='information', body='bridge payload')
Path(os.environ['FIXTURE'], 'guest-' + str(run)).write_text(channel.name)
""")
        added = self.command('ltc-db', 'task', 'add', 'app', 'Second task')
        self.assertEqual(added.returncode, 0, added.stderr)

        def chef(tool, **arguments):
            request = {'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1,
                       'params': {'name': tool, 'arguments': arguments}}
            result = subprocess.run([sys.executable, '-I', BIN / 'ltc_chef_tools.py', 'codex',
                                     self.db, 'app', self.project],
                                    env=self.env, text=True, capture_output=True, timeout=10,
                                    input=json.dumps(request) + '\n')
            self.assertEqual(result.returncode, 0, result.stderr)
            response = json.loads(result.stdout)['result']
            self.assertFalse(response.get('isError'), response)
            return json.loads(response['content'][0]['text'])

        self.assertEqual(chef('mail_wait', seconds=0), {'mail_pending': False})
        for run in (1, 2):
            code, receipt = self.cook(str(run), ISOLATION_TEST='1')
            self.assertEqual((code, receipt['run_id']), (0, run), receipt)
            terminal = 't' + str(run)
            args = json.loads((self.root / (terminal + '.command')).read_text())
            self.assertTrue(any(str(arg).endswith('ltc_isolated_cook.py') for arg in args))
            spoofed = subprocess.run(args, text=True, capture_output=True, cwd=receipt['worktree'],
                                     env=self.env, timeout=12)
            self.assertNotEqual(spoofed.returncode, 0)
            with subprocess.Popen(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=receipt['worktree'],
                                  env=self.env | {'HC_TERMINAL_ID': terminal}) as child:
                try:
                    if run == 1:
                        for _ in range(150):
                            if (self.root / 'guest-ready').exists() or child.poll() is not None:
                                break
                            time.sleep(0.02)
                        if not (self.root / 'guest-ready').exists():
                            self.fail(f'Cook bridge did not start: {child.communicate(timeout=5)}')
                        sent = chef('mail_send', recipient='cook:1', request_key='chef-1', kind='information',
                                    body='Chef reply on the narrow channel')
                    stdout, stderr = child.communicate(timeout=15)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.communicate(timeout=12)
                self.assertEqual(child.returncode, 0, (stdout, stderr))
        self.assertEqual(chef('mail_status', message_id=sent['id'])['state'], 'acknowledged')
        report = self.sql('SELECT run_id,outcome FROM cook_reports ORDER BY run_id')
        self.assertEqual(report, [(1, 'isolated'), (2, 'isolated')])
        self.assertNotEqual((self.root / 'guest-1').read_text(), (self.root / 'guest-2').read_text())
        self.assertEqual(list(self.root.glob('registry.sqlite.isolated-private/run-*')), [])
        delivery = chef('mail_receive')
        self.assertEqual((delivery['sender'], delivery['body']), ('cook:1', 'bridge payload'))
        maildb = self.root / 'registry.sqlite.isolated-private' / 'mail.sqlite'
        with sqlite3.connect(maildb) as conn:
            self.assertEqual(conn.execute(
                "SELECT sender FROM messages WHERE recipient='cook:1' ORDER BY sequence").fetchall(),
                [('chef:1',), ('cook:2',)])
        terminal = self.root / 't1.terminal'
        terminal.write_text(json.dumps({**json.loads(terminal.read_text()), 'state': 'finished'}))
        resumed = self.command('ltc-resume', '--fresh', '1', env=self.env | {'ISOLATION_TEST': '1'})
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        resumed_id = json.loads(resumed.stdout)['run_id']
        args = json.loads((self.root / f't{resumed_id}.command').read_text())
        self.assertTrue(any(str(arg).endswith('ltc_isolated_cook.py') for arg in args))
        self.assertIn('ltc-cook-bridge ack', args[-1])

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
