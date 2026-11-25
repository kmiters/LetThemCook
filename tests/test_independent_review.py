"""Exercise report, review and acceptance through the registered Cook/Chef entry points."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import test_launch_recovery as launch_fixture
from test_chef_native import claude_events

BIN = launch_fixture.BIN
sys.path.insert(0, str(BIN))
from ltc_chef_tools import execute
from ltc_harness import toml_value
from ltc_launch import task_lock
from ltc_review import codex_command, request_review
from ltc_review_records import reviewer_route


class IndependentReviewTest(unittest.TestCase):
    setUp = launch_fixture.LaunchRecoveryTest.setUp
    script = launch_fixture.LaunchRecoveryTest.script
    command = launch_fixture.LaunchRecoveryTest.command
    cook = launch_fixture.LaunchRecoveryTest.cook
    sql = launch_fixture.LaunchRecoveryTest.sql
    tree = launch_fixture.LaunchRecoveryTest.tree
    poll_for = launch_fixture.LaunchRecoveryTest.poll_for

    def run_json(self, *args, **kwargs):
        result = self.command(*args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def start_cook(self, *, acknowledge=True):
        code, launch = self.cook('1', '--role', 'developer')
        self.assertEqual(code, 0, launch)
        self.cook_env = self.env | {'HC_TERMINAL_ID': 't1'}
        self.worktree = self.tree()
        if acknowledge:
            self.acknowledge(launch['launch']['delivery'])
        self.source = self.stage('ready for review\n')

    def acknowledge(self, delivery):
        return self.run_json('ltc-launch-ack', '--db', str(self.db), delivery, env=self.cook_env, cwd=self.worktree)

    def stage(self, change):
        (self.worktree / 'tracked').write_text(change)
        subprocess.run([self.git, '-C', self.worktree, 'add', 'tracked'], check=True)
        return subprocess.check_output([self.git, '-C', self.worktree, 'write-tree'], text=True).strip()

    def report(self, tree=None, *, validation='Ran the fixture checks', ok=True):
        args = ('ltc-report', '--outcome', 'Implemented task', '--validation', validation)
        if tree is not None:
            args += ('--source-tree', tree)
        if ok:
            return self.run_json(*args, env=self.cook_env, cwd=self.worktree)
        result = self.command(*args, env=self.cook_env, cwd=self.worktree)
        self.assertNotEqual(result.returncode, 0)
        return result.stderr

    def set_mode(self, mode='advisory', *options):
        return self.run_json('ltc-db', 'project', 'review', 'app', '--mode', mode, *options)

    def paused_source_report(self, sql):
        self.start_cook()
        self.script('git', '''import os, sys, time
from pathlib import Path
root = Path(os.environ['FIXTURE'])
seen = root / 'report-git-seen'
if '--no-optional-locks' in sys.argv and not seen.exists():
    seen.touch()
    for _ in range(400):
        if (root / 'report-git-release').exists(): break
        time.sleep(.02)
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
        command = [BIN / 'ltc-report', '--outcome', 'Implemented task', '--validation',
                   'Ran the fixture checks', '--source-tree', self.source]
        with subprocess.Popen(command, env=self.cook_env, cwd=self.worktree,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                self.poll_for(self.root / 'report-git-seen')
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    writer.execute(sql)
            finally:
                (self.root / 'report-git-release').touch()
                output, error = process.communicate(timeout=30)
        return process.returncode, output, error

    def test_source_report_allows_unrelated_write_during_git_and_retries(self):
        code, output, error = self.paused_source_report(
            "INSERT INTO tasks(project_id,title) VALUES (1,'independent')")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['source_tree'], self.source)
        self.assertEqual(len(self.sql('SELECT id FROM cook_reports')), 1)

    def test_source_report_refuses_identity_change_during_git(self):
        code, output, error = self.paused_source_report("UPDATE cook_runs SET terminal='changed' WHERE id=1")
        self.assertNotEqual(code, 0, output)
        self.assertIn('identity or closure state changed', error)
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='cook_reports'"), [])

    def test_source_report_stops_after_repeated_registry_changes(self):
        self.start_cook()
        self.script('git', '''import os, sqlite3, sys
if '--no-optional-locks' in sys.argv:
    with sqlite3.connect(os.environ['LTC_DB'], timeout=2) as conn:
        conn.execute("UPDATE tasks SET title=title || 'x' WHERE id=1")
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
        error = self.report(self.source, ok=False)
        self.assertIn('Registry kept changing during Git verification', error)
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='cook_reports'"), [])

    def review(self, report_id, *options):
        return self.run_json('ltc-review', 'app', str(report_id), *options)

    def fake_reviewer(self):
        self.script('claude', f"""import json, os, sys, time
from pathlib import Path
root = Path({str(self.root)!r})
args = sys.argv[1:]
assert args[args.index('--tools') + 1] == ''
assert args[args.index('--mcp-config') + 1] == '{{"mcpServers":{{}}}}'
assert '--restricted' in args and '--strict-mcp-config' in args
assert '--no-session-persistence' in args and '--resume' not in args
assert '--permission-mode' in args and args[args.index('--permission-mode') + 1] == 'dontAsk'
assert 'HC_TERMINAL_ID' not in os.environ and 'LTC_DB' not in os.environ
assert not list(Path.cwd().iterdir()) and Path.cwd() != root
review = json.load(sys.stdin)
with (root / 'reviews').open('a') as log:
    print(json.dumps(dict(review, model=args[args.index('--model') + 1],
                          effort=args[args.index('--effort') + 1])), file=log)
mode = root / 'review-mode'
if mode.exists() and mode.read_text() == 'pause':
    for _ in range(250):
        if not mode.exists():
            break
        time.sleep(.02)
if mode.exists() and mode.read_text() == 'fail':
    sys.exit(4)
session = args[args.index('--session-id') + 1]
if mode.exists() and mode.read_text() == 'spoof':
    session = 'different-session'
print(json.dumps(dict(type='result', subtype='success', is_error=False, session_id=session,
    structured_output=dict(summary='No actionable findings', verification_limits='Claims only', findings=[]))))
""")

    def reviewer_calls(self):
        log = self.root / 'reviews'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_codex_project_route_and_claude_review_migration(self):
        self.fake_reviewer()
        self.set_mode()
        self.start_cook()
        first = self.report(self.source)['report_id']
        old = self.review(first)['attempt']
        self.sql('ALTER TABLE cook_review_policy DROP COLUMN harness')
        self.sql('ALTER TABLE cook_review_attempts DROP COLUMN harness')
        self.sql('ALTER TABLE cook_review_attempts DROP COLUMN native_session_id')
        self.assertEqual(self.run_json('ltc-db', 'project', 'review', 'app')['harness'], 'claude')
        self.assertEqual(self.review(first, '--status')['attempt'], old)
        self.assertEqual(self.set_mode('required', '--harness', 'codex', '--profile', 'complex')['harness'], 'codex')
        (self.root / 'codex').unlink()
        session = str(uuid4())
        self.script('codex', f"""import json, os, sys
args = sys.argv[1:]
assert args[args.index('--model') + 1] == 'gpt-6.2-astra'
assert 'model_reasoning_effort="high"' in args
assert args[args.index('--sandbox') + 1] == 'read-only'
assert '--ignore-user-config' in args and '--ephemeral' in args
assert 'HC_TERMINAL_ID' not in os.environ and 'LTC_DB' not in os.environ
assert 'revised for Codex' in json.load(sys.stdin)['diff']
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)))
emit('thread.started', thread_id={session!r})
emit('turn.started')
emit('item.completed', item=dict(type='agent_message', text=json.dumps(
    dict(summary='Revised', findings=[], verification_limits='Claims only'))))
emit('turn.completed')
""")
        tree = self.stage('revised for Codex\n')
        second = self.report(tree, validation='Checked Codex revision')['report_id']
        reviewed = self.review(second)
        self.assertEqual((reviewed['state'], reviewed['harness']), ('completed', 'codex'))
        attempt = reviewed['attempt']
        self.assertEqual((attempt['native_session_id'], attempt['model'], attempt['reasoning_effort']),
                         (session, 'gpt-6.2-astra', 'high'))
        self.assertEqual(self.review(first, '--status')['attempt'], old)
        self.assertEqual(self.authorize(second, tree).returncode, 0)

    def authorize(self, report_id, tree=None):
        base = self.sql('SELECT base FROM cook_runs WHERE id=1')[0][0]
        branch = subprocess.check_output([self.git, '-C', self.project, 'symbolic-ref', 'HEAD'], text=True).strip()
        return self.command('ltc-cook-control', 'authorize', '1', '--report-id', str(report_id),
                            '--approval', 'fixture user event', '--source-tree', tree or self.source,
                            '--target', branch, '--target-before', base)

    def test_existing_registry_defaults_off_and_legacy_contracts_are_unchanged(self):
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'cook_review_%'"), [])
        self.assertEqual(self.run_json('ltc-db', 'project', 'review', 'app')['mode'], 'off')
        self.start_cook()
        self.assertNotIn('--source-tree', (self.root / 'launch-argv').read_text())
        report = self.report()
        self.assertEqual(report, self.report())
        self.assertNotIn('review_mode', self.run_json('ltc-db', 'task', 'show', '1', '--report', str(report['report_id'])))
        self.fake_reviewer()
        self.assertEqual(self.review(report['report_id'])['state'], 'off')
        self.assertEqual(self.reviewer_calls(), [])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'cook_review_%'"), [])
        self.assertEqual(self.authorize(report['report_id']).returncode, 0)

    def test_reviewer_cook_reports_findings_without_creating_an_independent_review(self):
        self.set_mode('required')
        code, launch = self.cook('1', '--role', 'reviewer')
        self.assertEqual(code, 0, launch)
        self.assertEqual(launch['role'], 'reviewer')
        self.cook_env = self.env | {'HC_TERMINAL_ID': 't1'}
        self.worktree = self.tree()
        self.acknowledge(launch['launch']['delivery'])
        tree = subprocess.check_output([self.git, '-C', self.worktree, 'write-tree'], text=True).strip()
        self.assertIn('implementation Cook run', self.report(tree, ok=False))
        report = self.run_json('ltc-report', '--outcome', 'Review findings', '--validation', 'Inspected the diff',
                               env=self.cook_env, cwd=self.worktree)
        self.assertEqual(self.review(report['report_id'])['state'], 'snapshot_missing')
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='cook_review_attempts'"), [])

    def test_required_review_via_chef_tool_uses_verified_tree_and_current_profile(self):
        self.fake_reviewer()
        self.assertNotEqual(self.command('ltc-db', 'project', 'review', 'app', '--mode', 'required',
                                         '--profile', 'inexistent').returncode, 0)
        self.assertEqual(self.set_mode('required', '--profile', 'complex')['profile'], 'complex')
        self.start_cook()
        self.assertIn('--source-tree', (self.root / 'launch-argv').read_text())
        (self.worktree / 'untracked').write_text('UNTRACKED SECRET')
        report_id = self.report(self.source)['report_id']
        focused = self.run_json('ltc-db', 'task', 'show', '1', '--report', str(report_id))
        self.assertEqual((focused['review_mode'], focused['source_tree']), ('required', self.source))
        self.assertEqual(self.review(report_id, '--status')['state'], 'pending')
        self.assertIn('requires a completed independent review', self.authorize(report_id).stdout)
        with patch.dict(os.environ, self.env, clear=True):
            output = execute('review_result', {'report_id': report_id}, self.db, 'app', self.project, 'codex', {})
        review = json.loads(output)
        self.assertEqual((review['state'], review['role'], review['source_tree']), ('completed', 'reviewer', self.source))
        attempt = review['attempt']
        self.assertEqual((attempt['model'], attempt['reasoning_effort']), ('opus', 'high'))
        self.assertEqual(len(attempt['evidence_sha256']), 64)
        self.assertEqual(review, self.review(report_id, '--retry'))
        call, = self.reviewer_calls()
        self.assertEqual((call['source_tree'], call['model'], call['effort']), (self.source, 'opus', 'high'))
        self.assertEqual(call['cook_validation'], 'Ran the fixture checks')
        self.assertIn('+ready for review', call['diff'])
        self.assertNotIn('UNTRACKED SECRET', str(call))
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_runs'), [(1,)])
        self.assertEqual(self.sql('SELECT status FROM tasks'), [('todo',)])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM cook_finalizations'), [(0,)])
        accepted = self.authorize(report_id)
        self.assertEqual(accepted.returncode, 0, accepted.stdout or accepted.stderr)
        self.stage('replaced after review\n')
        self.assertEqual(self.review(report_id)['state'], 'stale')
        self.assertEqual(self.review(report_id, '--status')['state'], 'completed')
        self.assertEqual(len(self.reviewer_calls()), 1)

    def test_spoofing_and_worktree_revisions_are_rejected_or_saved_as_failures(self):
        self.fake_reviewer()
        self.set_mode()
        self.start_cook(acknowledge=False)
        self.assertIn('acknowledged launch', self.report(self.source, ok=False))
        delivery = self.sql('SELECT delivery FROM cook_launches')[0][0]
        self.acknowledge(delivery)
        data = Path(self.root / 't1.terminal')
        original = data.read_text()
        terminal = json.loads(original)
        terminal['labels']['ltc.generation'] = '88'
        data.write_text(json.dumps(terminal))
        self.assertIn('live reporting Cook', self.report(self.source, ok=False))
        data.write_text(original)
        self.assertIn('full Git tree', self.report('HEAD', ok=False))
        report_id = self.report(self.source)['report_id']
        wrong_chef = self.command('ltc-review', 'app', str(report_id), env=self.cook_env)
        self.assertIn('does not match the project binding', wrong_chef.stderr)
        other = self.root / 'other'
        subprocess.run([self.git, 'init', '-q', other], check=True)
        self.run_json('ltc-db', 'project', 'add', 'other', str(other), '--space', 'foreign')
        self.assertNotEqual(self.command('ltc-review', 'other', str(report_id)).returncode, 0)
        revised = self.stage('revised version\n')
        self.assertIn('different version evidence', self.report(revised, ok=False))
        self.assertEqual(self.review(report_id)['state'], 'failed')
        self.assertEqual(self.reviewer_calls(), [])
        self.assertIn('differs from the Cook report snapshot', self.authorize(report_id, revised).stdout)
        new_id = self.report(revised, validation='Rechecked revised version')['report_id']
        mode = self.root / 'review-mode'
        mode.write_text('spoof')
        failed = self.review(new_id)
        self.assertEqual(failed['state'], 'failed')
        self.assertIn('requested session', failed['attempt']['reason'])
        self.assertEqual(self.review(new_id), failed)
        mode.unlink()
        self.assertEqual(self.review(new_id, '--retry')['state'], 'completed')
        self.assertEqual(self.sql('SELECT id,state FROM cook_review_attempts ORDER BY id'),
                         [(1, 'failed'), (2, 'failed'), (3, 'completed')])

    def test_parallel_requests_and_interrupted_attempt(self):
        self.fake_reviewer()
        self.set_mode()
        self.start_cook()
        report_id = self.report(self.source)['report_id']
        mode = self.root / 'review-mode'
        mode.write_text('pause')
        with subprocess.Popen([BIN / 'ltc-review', 'app', str(report_id)], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                self.poll_for(self.root / 'reviews')
                self.assertEqual(self.review(report_id)['state'], 'running')
                self.stage('changed during review\n')
            finally:
                mode.unlink()
            stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)['state'], 'failed')
        self.assertEqual(len(self.reviewer_calls()), 1)
        new_tree = self.stage('next version\n')
        new_id = self.report(new_tree, validation='Checked new version')['report_id']
        with task_lock(self.db, 1):
            self.assertEqual(self.review(new_id)['state'], 'busy')
        self.sql("""INSERT INTO cook_review_attempts(report_id,session_id,profile,base,source_tree,state)
                 SELECT ?, 'interrupted-session', 'routine', base, ?, 'running' FROM cook_runs WHERE id=1""",
                 new_id, new_tree)
        with task_lock(self.db, 1):
            self.assertEqual(self.review(new_id, '--status')['state'], 'running')
        self.assertIn('interrupted', self.review(new_id, '--status')['attempt']['reason'])
        self.assertEqual(self.review(new_id, '--retry')['state'], 'completed')


@unittest.skipUnless(os.environ.get('LTC_TEST_NATIVE_REVIEW') == '1', 'opt-in local reviewer permission test')
class NativeReviewerTest(unittest.TestCase):
    def native_review(self, harness):
        if not shutil.which(harness):
            self.skipTest(harness + ' unavailable')
        received = []
        review = {'summary': 'Fixture', 'findings': [], 'verification_limits': 'Claims only'}

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                if harness == 'claude':
                    events = claude_events('review', 'StructuredOutput', review)
                else:
                    item = {'type': 'message', 'id': 'msg_review', 'role': 'assistant', 'status': 'completed',
                            'content': [{'type': 'output_text', 'text': json.dumps(review), 'annotations': []}]}
                    events = [
                        ('response.created', {'response': {'id': 'resp_review', 'status': 'in_progress', 'output': []}}),
                        ('response.output_item.done', {'output_index': 0, 'item': item}),
                        ('response.completed', {'response': {'id': 'resp_review', 'status': 'completed', 'output': [item]}}),
                    ]
                for event, payload in events:
                    body = json.dumps(dict(payload, type=event))
                    self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())

            def log_message(self, *_):
                pass

        with (tempfile.TemporaryDirectory(prefix='ltc-native-review-') as home,
              ThreadingHTTPServer(('127.0.0.1', 0), Provider) as server,
              tempfile.TemporaryFile() as lock):
            config = Path(home) / '.claude'
            config.mkdir()
            (config / 'settings.json').write_text('{"permissions":{"allow":["Bash","Edit","Write"]}}')
            (config / 'CLAUDE.md').write_text('HOST_FIXTURE_INSTRUCTIONS')
            (Path(home) / '.claude.json').write_text('{"mcpServers":{"outside":{"command":"/usr/bin/false"}}}')
            codex_home = Path(home) / '.codex'
            codex_home.mkdir()
            (codex_home / 'config.toml').write_text('sandbox_mode="danger-full-access"\n'
                'developer_instructions="HOST_FIXTURE_INSTRUCTIONS"\n'
                '[mcp_servers.outside]\ncommand="/usr/bin/false"\n')
            provider = f'http://127.0.0.1:{server.server_port}'
            env = dict(HOME=home, PATH=os.environ['PATH'], CLAUDE_CONFIG_DIR=str(config), LANG='en_US.UTF-8',
                       ANTHROPIC_API_KEY='fixture', ANTHROPIC_BASE_URL=provider,
                       CODEX_HOME=str(codex_home), OPENAI_API_KEY='fixture', OPENAI_BASE_URL=provider + '/v1',
                       HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1',
                       ALL_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1,localhost')
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            try:
                def local_codex(*args):
                    command = codex_command(*args)
                    fixture = {'name': 'fixture', 'wire_api': 'responses', 'base_url': provider + '/v1',
                               'env_key': 'OPENAI_API_KEY', 'supports_websockets': False,
                               'request_max_retries': 0, 'stream_max_retries': 0}
                    command[1:1] = ['-c', 'model_provider="fixture"', '-c',
                                    'model_providers.fixture=' + toml_value(fixture)]
                    return command

                with (patch.dict(os.environ, env, clear=True),
                      patch('ltc_review.codex_command', side_effect=local_codex)):
                    result, native_session = request_review(reviewer_route('routine', harness), str(uuid4()),
                                                            'Fixture instructions', '{"fixture":"review data"}',
                                                            lock.fileno())
            finally:
                server.shutdown()
                listener.join()
        self.assertEqual(result, review)
        self.assertEqual(str(UUID(native_session)), native_session)
        request, = received
        expected = ['StructuredOutput'] if harness == 'claude' else []
        self.assertEqual([tool['name'] for tool in request.get('tools', [])], expected)
        payload = json.dumps(request)
        self.assertIn('Fixture instructions', payload)
        self.assertIn('review data', payload)
        self.assertNotIn('HOST_FIXTURE_INSTRUCTIONS', payload)

    def test_claude_native_catalog(self):
        self.native_review('claude')

    def test_codex_native_catalog(self):
        self.native_review('codex')
