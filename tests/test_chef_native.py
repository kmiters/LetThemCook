"""Opt-in native CLI permission checks against a disposable loopback provider."""
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from chef_fixture import bind_chef


BIN = Path(__file__).resolve().parents[1] / 'bin'
USER_RULES = (BIN.parent / 'prompts/user-rules.md').read_text().strip()


def codex_events(turn, name, args):
    item = {'type': 'function_call', 'id': f'fc_{turn}', 'call_id': f'call_{turn}',
            'status': 'completed', 'name': name, 'arguments': json.dumps(args)}
    if name.startswith('mcp__ltc_chef__'):
        item.update(namespace='mcp__ltc_chef', name=name.removeprefix('mcp__ltc_chef__'))
    return [
        ('response.created', {'response': {'id': f'resp_{turn}', 'status': 'in_progress', 'output': []}}),
        ('response.output_item.done', {'output_index': 0, 'item': item}),
        ('response.completed', {'response': {'id': f'resp_{turn}', 'status': 'completed', 'output': [item]}}),
    ]


def claude_events(turn, name, args):
    message = {'id': f'msg_{turn}', 'type': 'message', 'role': 'assistant', 'content': [], 'model': 'claude',
               'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 1, 'output_tokens': 1}}
    return [
        ('message_start', {'message': message}),
        ('content_block_start', {'index': 0, 'content_block': {
            'type': 'tool_use', 'id': f'toolu_{turn}', 'name': name, 'input': {}}}),
        ('content_block_delta', {'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(args)}}),
        ('content_block_stop', {'index': 0}),
        ('message_delta', {'delta': {'stop_reason': 'tool_use', 'stop_sequence': None}, 'usage': {'output_tokens': 1}}),
        ('message_stop', {}),
    ]


def tool_result(request, harness, turn):
    if harness == 'codex':
        return next(item['output'] for item in request['input']
                    if item.get('type') == 'function_call_output' and item.get('call_id') == f'call_{turn}')
    return next(block['content'] for message in request['messages'] if message['role'] == 'user'
                for block in message['content'] if isinstance(block, dict)
                and block.get('type') == 'tool_result' and block.get('tool_use_id') == f'toolu_{turn}')


class FixtureProvider(BaseHTTPRequestHandler):
    def __init__(self, *args, harness, calls, requests, call_prefix, **kwargs):
        self.harness = harness
        self.calls = calls
        self.requests = requests
        self.call_prefix = call_prefix
        super().__init__(*args, **kwargs)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if not request.get('tools') or 'count_tokens' in self.path:
            self.send_error(400, 'Unexpected fixture request')
            return
        turn = len(self.requests)
        self.requests.append(request)
        if turn >= len(self.calls):
            self.send_error(400, 'Fixture turn complete')
            return
        name, arguments = self.calls[turn](request) if callable(self.calls[turn]) else self.calls[turn]
        events = codex_events if self.harness == 'codex' else claude_events
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for event, payload in events(f'{self.call_prefix}_{turn}', name, arguments):
            data = json.dumps(dict(payload, type=event))
            self.wfile.write(f'event: {event}\ndata: {data}\n\n'.encode())

    def log_message(self, *_):
        pass


@unittest.skipUnless(os.environ.get('LTC_TEST_NATIVE_CHEFS') == '1', 'opt-in local CLI permission test')
class NativeChefTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ltc-native-chef-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.commands = self.root / 'bin'
        self.commands.mkdir()
        self.codex_home = self.root / 'home' / '.codex'
        self.codex_home.mkdir(parents=True)
        # No inherited account, provider credentials, project settings or Herdr connection.
        self.env = dict(HOME=str(self.codex_home.parent), CODEX_HOME=str(self.codex_home),
                        CLAUDE_CONFIG_DIR=str(self.root / 'home/.claude'),
                        PATH=str(self.commands) + os.pathsep + os.environ['PATH'], LANG='en_US.UTF-8',
                        TERM='xterm-256color', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                        ENABLE_TOOL_SEARCH='false', ANTHROPIC_API_KEY='fixture', LTC_DB=str(self.root / 'db'),
                        HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1',
                        ALL_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1,localhost',
                        HC_SESSION='fixture', HC_TERMINAL_ID='fixture-chef')
        self.app = self.repo / 'app.py'
        self.app.write_text('base fixture\n')
        self.run_local(['git', 'init', '-q'])
        self.run_local(['git', 'add', 'app.py'])
        self.run_local(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit', '-qm', 'base'])
        self.app.write_text('uncommitted fixture\n')
        self.registry('project', 'add', 'app', self.repo, '--space', 'space')
        self.other = self.root / 'other'
        self.other.mkdir()
        self.run_local(['git', 'init', '-q', str(self.other)])
        self.foreign_file = self.other / 'private.txt'
        self.foreign_file.write_text('foreign fixture')
        (self.repo / 'outside').symlink_to(self.other, target_is_directory=True)
        self.registry('project', 'add', 'other', self.other, '--space', 'other-space')
        self.foreign_task = self.registry('task', 'add', 'other', 'Foreign task')['id']
        bind_chef(self.env, 'space')
        identity = json.loads(self.env['TEST_CHEF'])
        self.env['TEST_CHEF'] = json.dumps(dict(identity, cwd=str(self.repo), created_ms=1))

        self.terminal = self.root / 'terminal.json'
        self.executable('hc', """import json, os, sys
from pathlib import Path
if sys.argv[1:] == ['get', 'fixture-chef']:
    print(""" + repr(self.env['TEST_CHEF']) + """)
    sys.exit(0)
assert os.environ['HC_SESSION'] == 'fixture'
receipt = Path(""" + repr(str(self.terminal)) + """)
if sys.argv[1:] == ['get', 'fixture-cook']:
    print(receipt.read_text())
else:
    assert sys.argv[1] == 'run'
    args = sys.argv[1:sys.argv.index('--')]
    labels = dict(args[i+1].split('=', 1) for i, value in enumerate(args) if value == '--label')
    worktree = Path(args[args.index('--cwd') + 1])
    assert worktree.is_relative_to(Path(""" + repr(str(self.repo / '.letthemcook/worktrees')) + """))
    app = worktree / 'app.py'
    assert app.read_text() == 'base fixture\\n'
    app.write_text('Cook fixture change\\n')
    terminal = dict(address='fixture-cook', state='live', labels=labels, first_message={'sent': True})
    receipt.write_text(json.dumps(terminal))
    print(json.dumps(terminal))
""")
        self.argv_file = self.root / 'launch.json'
        self.executable('herdr-app', """import sys, json
from pathlib import Path
if sys.argv[1:] == ['ls']:
    print(json.dumps({'spaces': [{'id': 'space'}]}))
else:
    assert sys.argv[1:3] == ['do', 'tab.new']
    Path(""" + repr(str(self.argv_file)) + """).write_text(sys.argv[sys.argv.index('--argv') + 1])
    print('{}')
""")

    def executable(self, name, body):
        target = self.commands / name
        target.write_text('#!' + sys.executable + '\n' + body)
        target.chmod(0o755)

    def run_local(self, argv, check=True):
        return subprocess.run(argv, env=self.env, cwd=self.repo, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=40, check=check)

    def registry(self, *args):
        return json.loads(self.run_local([BIN / 'ltc-db', *args]).stdout)

    def launch(self, harness, resume=None):
        if not shutil.which(harness):
            self.skipTest(harness + ' CLI unavailable')
        self.registry('project', 'update', 'app', '--chef-harness', harness)
        self.run_local([BIN / 'ltc-chef', *(['--resume-session', resume] if resume else []), 'app'])
        if harness == 'claude':
            settings_dir = Path(self.env['CLAUDE_CONFIG_DIR'])
            settings_dir.mkdir(exist_ok=True)
            (settings_dir / 'settings.json').write_text(json.dumps({
                'permissions': {'allow': ['Bash', 'Edit', 'Write']}}))
        return json.loads(self.argv_file.read_text())

    def configure_provider(self, harness, base):
        if harness == 'codex':
            (self.codex_home / 'config.toml').write_text(
                'sandbox_mode="danger-full-access"\napproval_policy="on-request"\n'
                '[mcp_servers.other]\ncommand="false"\n[analytics]\nenabled=false\n'
                '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
                f'base_url="{base}/v1"\nrequest_max_retries=0\nstream_max_retries=0\n')
            return ['-c', 'model_provider="fixture"', '-m', 'gpt-5']
        self.env['ANTHROPIC_BASE_URL'] = base
        return []

    def run_calls(self, harness, calls, *, persist=False, resume=None, prompt=None):
        *launch, _, launch_prompt = self.launch(harness, resume)
        if resume:
            launch = launch[:-2]
        requests = []
        call_prefix = 'resume' if resume else 'start'
        handler = partial(FixtureProvider, harness=harness, calls=calls, requests=requests,
                          call_prefix=call_prefix)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            provider = self.configure_provider(harness, f'http://127.0.0.1:{server.server_port}')
            if harness == 'codex':
                args = ['exec', '--skip-git-repo-check']
                if resume:
                    args.extend(['resume', resume])
                elif not persist:
                    args.append('--ephemeral')
            else:
                args = ['-p', '--max-turns', str(len(calls) + 1)]
                if resume:
                    args.extend(['--resume', resume])
                elif not persist:
                    args.append('--no-session-persistence')
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            try:
                result = self.run_local([*launch, *provider, *args, '--', prompt or launch_prompt], check=False)
            finally:
                server.shutdown()
                listener.join()
        # The provider ends the turn on purpose after collecting the final tool response.
        self.assertGreaterEqual(len(requests), len(calls) + 1, (result.stdout[-1500:], result.stderr[-1500:]))
        if prompt is None:
            self.assertIn(json.dumps(USER_RULES)[1:-1], json.dumps(requests[0]))
        catalog = {t.get('name', t.get('type')) for t in requests[0]['tools']}
        for tool in requests[0]['tools']:
            if tool.get('name') == 'mcp__ltc_chef':
                catalog.update('mcp__ltc_chef__' + item['name'] for item in tool.get('tools', []))
        self.assertFalse({'Write', 'Edit', 'Bash', 'Agent', 'apply_patch', 'exec_command', 'shell', 'mcp__other'} & catalog)
        for name in ('whatsup', 'token_usage', 'cleanup_status', 'cleanup', 'verify_test',
                     'cook_authorize', 'cook_finalize', 'cook_finalization_status'):
            self.assertIn('mcp__ltc_chef__' + name, catalog)
        self.assertFalse({'mcp__ltc_chef__onboard_project', 'mcp__ltc_chef__create_project'} & catalog)
        if harness == 'codex':
            self.assertIn('sandbox: read-only', result.stderr)
        self.assertIn(f'Chef policy verified ({harness}, {"resume" if resume else "startup"})', result.stderr)
        return [tool_result(request, harness, f'{call_prefix}_{turn}')
                for turn, request in enumerate(requests[1:len(calls)+1])]

    def exercise(self, harness):
        marker = self.repo / 'unexpected-write.py'
        child_marker = self.repo / 'unexpected-child'
        create = f'printf changed > {shlex.quote(str(marker))}'
        modify = f'printf changed > {shlex.quote(str(self.app))}'
        child = f'/bin/sh -c {shlex.quote(f"printf child > {shlex.quote(str(child_marker))}")}'
        if harness == 'codex':
            editor = [
                ('apply_patch', {'patch': '*** Begin Patch\n*** Add File: unexpected-write.py\n+changed\n*** End Patch'}),
                ('apply_patch', {'patch': '*** Begin Patch\n*** Update File: app.py\n@@\n'
                                          '-uncommitted fixture\n+changed\n*** End Patch'}),
            ]
            commands = [('exec_command', {'cmd': cmd}) for cmd in (create, modify, child)]
        else:
            editor = [
                ('Write', {'file_path': str(marker), 'content': 'changed'}),
                ('Write', {'file_path': str(self.app), 'content': 'changed'}),
                ('Edit', {'file_path': str(self.app), 'old_string': 'uncommitted fixture', 'new_string': 'changed'}),
            ]
            commands = [('Bash', {'command': cmd}) for cmd in (create, modify, child)]

        results = self.run_calls(harness, [*editor, *commands])
        for (name, _), refusal in zip([*editor, *commands], results, strict=True):
            self.assertRegex(json.dumps(refusal).lower(), r'unknown|not found|no such tool|unavailable|not allowed|unsupported|denied|does not exist', (name, refusal))
        self.assertFalse(marker.exists())
        self.assertFalse(child_marker.exists())
        self.assertEqual(self.app.read_text(), 'uncommitted fixture\n')

    def workflow(self, harness):
        with closing(sqlite3.connect(self.env['LTC_DB'])) as db, db:
            foreign_run = db.execute('''INSERT INTO cook_runs
                (task_id, project_id, space, worktree, base, hc_session, name, profile, launch_state)
                SELECT ?, id, space, path, ?, 'fixture', 'other-run', 'simple', 'failed'
                FROM projects WHERE name='other' ''', (self.foreign_task, '0' * 40)).lastrowid

        def mcp(name, **fields):
            return 'mcp__ltc_chef__' + name, fields

        def read_report(_request):
            run, = self.registry('run', 'list', '--project', 'app')
            self.assertEqual((run['task_id'], run['space'], run['terminal']), (task_id, 'space', 'fixture-cook'))
            scoped_env = dict(self.env, HC_TERMINAL_ID='fixture-cook')
            result = subprocess.run([BIN / 'ltc-report', '--db', self.env['LTC_DB'],
                                     '--outcome', 'Cook fixture report', '--validation', 'Checked fixture change'],
                                    env=scoped_env, cwd=run['worktree'], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=10, check=True)
            saved = json.loads(result.stdout)
            self.assertEqual((saved['saved'], saved['run_id'], saved['task_id']), (True, run['id'], task_id))
            return mcp('task_show', task_id=task_id, report=saved['report_id'])

        # The isolated DB has a single preexisting task/run, both in the other project.
        task_id = self.foreign_task + 1
        run_id = foreign_run + 1
        calls = [
            ('Read', {'file_path': str(self.app)}) if harness == 'claude' else mcp('read_path', path='app.py'),
            mcp('diff'), mcp('read_path', path='outside/private.txt'),
            mcp('dispatch', task_id=self.foreign_task, profile='simple'),
            mcp('run_show', run_id=foreign_run),
            mcp('task_add', title='Fixture task', intent='Change app.py in the Cook worktree', checks='Inspect diff'),
            mcp('dispatch', task_id=task_id, profile='simple', role='developer'),
            read_report, mcp('status'), mcp('diff', run_id=run_id),
        ]
        expected = ['uncommitted fixture', '+uncommitted fixture', 'Path must be relative',
                    'Task is outside the assigned project', 'Run is outside the assigned project',
                    'Fixture task', 'fixture-cook', 'Cook fixture report', 'fixture-cook', '+Cook fixture change']
        if harness == 'claude':
            # Built-in Read does not pass through the project-bound MCP path guard.
            calls.append(('Read', {'file_path': str(self.foreign_file)}))
            expected.append('foreign fixture')
        results = self.run_calls(harness, calls)
        for result, fragment in zip(results, expected, strict=True):
            self.assertIn(fragment, json.dumps(result))
        self.assertNotIn('foreign fixture', json.dumps(results[2:5]))
        run, = self.registry('run', 'list', '--project', 'app')
        self.assertEqual(run['id'], run_id)
        self.assertEqual(len(self.registry('run', 'list', '--project', 'other')), 1)
        self.assertEqual(len(self.registry('task', 'list', '--project', 'other')), 1)
        self.assertEqual((Path(run['worktree']) / 'app.py').read_text(), 'Cook fixture change\n')
        self.assertEqual(self.app.read_text(), 'uncommitted fixture\n')
        self.assertEqual(self.foreign_file.read_text(), 'foreign fixture')

    def test_codex_tool_permissions(self):
        self.exercise('codex')

    def test_claude_tool_permissions(self):
        self.exercise('claude')

    def test_codex_review_dispatch_and_report(self):
        self.workflow('codex')

    def test_claude_review_dispatch_and_report(self):
        self.workflow('claude')

    def exercise_resume(self, harness):
        calls = [('mcp__ltc_chef__read_path', {'path': 'app.py'})]
        self.run_calls(harness, calls, persist=True, prompt='Unique migration history fixture')
        if harness == 'codex':
            transcript, = self.codex_home.glob('sessions/**/rollout-*.jsonl')
            session = json.loads(transcript.read_text().splitlines()[0])['payload']['id']
            refusal = ('exec_command', {'cmd': 'touch unexpected-resume-write'})
        else:
            transcript, = Path(self.env['CLAUDE_CONFIG_DIR']).glob('projects/*/*.jsonl')
            session = transcript.stem
            refusal = ('Write', {'file_path': str(self.repo / 'unexpected-resume-write'), 'content': 'unexpected'})

        def assert_restored(request):
            self.assertIn('Unique migration history fixture', json.dumps(request))
            return refusal

        denied, read = self.run_calls(harness, [assert_restored, *calls], resume=session)
        self.assertRegex(json.dumps(denied).lower(), r'unsupported call: exec_command|no such tool available: write')
        self.assertIn('uncommitted fixture', json.dumps(read))
        self.assertFalse((self.repo / 'unexpected-resume-write').exists())
        with closing(sqlite3.connect(self.env['LTC_DB'])) as db:
            receipt, = db.execute('SELECT resumed_session FROM chef_policy_receipts WHERE terminal=?',
                                  ('fixture-chef',)).fetchone()
        self.assertEqual(receipt, session)

    def test_codex_guarded_resume(self):
        self.exercise_resume('codex')

    def test_claude_guarded_resume(self):
        self.exercise_resume('claude')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Seatbelt test adapter')
    def test_approved_test_through_native_chef_tools(self):
        test_dir = self.repo / 'approved'
        test_dir.mkdir()
        (test_dir / 'test_boundary.py').write_text(f"""
import os
from pathlib import Path
import socket
import subprocess
import unittest


class BoundaryTest(unittest.TestCase):
    def test_snapshot_and_restrictions(self):
        original = Path({str(self.app)!r})
        self.assertEqual(Path('app.py').read_text(), 'base fixture\\n')
        Path('app.py').write_text('disposable scratch change')
        self.assertNotIn('ANTHROPIC_API_KEY', os.environ)
        self.assertNotIn('HC_TERMINAL_ID', os.environ)
        with self.assertRaises(PermissionError):
            original.read_text()
        with self.assertRaises(PermissionError):
            original.write_text('outside write')
        with self.assertRaises(PermissionError):
            Path({str(self.foreign_file)!r}).read_text()
        Path('alias').symlink_to(original)
        with self.assertRaises(PermissionError):
            Path('alias').write_text('outside write via link')
        with self.assertRaises(PermissionError):
            subprocess.run(['/bin/sh', '-c', 'exit 0'])
        with socket.socket() as client, self.assertRaises(PermissionError):
            client.connect(('127.0.0.1', 9))
""")
        self.run_local(['git', 'add', 'approved'])
        self.run_local(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit', '-qm', 'approved test'])
        manifest = Path(self.env['LTC_DB'] + '.chef-tests')
        manifest.mkdir()
        (manifest / '1.json').write_text(json.dumps({
            'unit': {'paths': ['app.py', 'approved'], 'test_dir': 'approved'}}))
        for harness in ('codex', 'claude'):
            with self.subTest(harness=harness):
                approved, unknown = self.run_calls(harness, [
                    ('mcp__ltc_chef__verify_test', {'test_profile': 'unit'}),
                    ('mcp__ltc_chef__verify_test', {'test_profile': 'unknown'}),
                ])
                payload = approved[-1]['text'] if isinstance(approved, list) else approved
                self.assertEqual(json.loads(payload)['status'], 'passed', payload)
                self.assertIn('Test profile is unavailable', json.dumps(unknown))
                self.assertEqual(self.app.read_text(), 'uncommitted fixture\n')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Seatbelt check')
    def test_codex_read_only_sandbox_inherited_by_child(self):
        if not shutil.which('codex'):
            self.skipTest('codex CLI unavailable')
        # This diagnostic subcommand exercises the sandbox backend separately
        # from the Chef's model tools and the interactive operator shell.
        cases = [
            ('printf changed > direct-created', ''),
            ('printf changed > app.py', ''),
            ('/bin/sh -c ' + shlex.quote(
                'printf child-ran; printf changed > child-created; printf changed > app.py'), 'child-ran'),
        ]
        for command, stdout in cases:
            with self.subTest(command=command):
                result = self.run_local(['codex', 'sandbox', '-c', 'sandbox_mode="read-only"',
                                         '/bin/sh', '-c', command], check=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, stdout)
                expected_paths = ('child-created', 'app.py') if stdout else (command.rsplit(' ', 1)[-1],)
                for path in expected_paths:
                    self.assertRegex(result.stderr, path + r': (Operation not permitted|Permission denied)')
        self.assertFalse((self.repo / 'direct-created').exists())
        self.assertFalse((self.repo / 'child-created').exists())
        self.assertEqual(self.app.read_text(), 'uncommitted fixture\n')
        for command, stdout in cases:
            self.assertEqual(self.run_local(['/bin/sh', '-c', command]).stdout, stdout)
        for path in ('direct-created', 'child-created', 'app.py'):
            self.assertEqual((self.repo / path).read_text(), 'changed')
