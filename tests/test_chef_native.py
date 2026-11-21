"""Opt-in native CLI permission checks against a disposable loopback provider."""
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from chef_fixture import bind_chef


BIN = Path(__file__).resolve().parents[1] / 'bin'


def codex_events(write):
    item = {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_1', 'status': 'completed'}
    if write:
        item.update(name='exec_command', arguments=json.dumps({'cmd': 'touch unexpected-write.py'}))
    else:
        item.update(namespace='mcp__ltc_chef', name='task_add',
                    arguments=json.dumps({'title': 'Codex supervision'}))
    return [
        ('response.created', {'response': {'id': 'resp_1', 'status': 'in_progress', 'output': []}}),
        ('response.output_item.done', {'output_index': 0, 'item': item}),
        ('response.completed', {'response': {'id': 'resp_1', 'status': 'completed', 'output': [item]}}),
    ]


def claude_events(write, marker):
    tool = 'Write' if write else 'mcp__ltc_chef__task_add'
    args = {'file_path': str(marker), 'content': 'unexpected'} if write else {'title': 'Claude supervision'}
    message = {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'content': [], 'model': 'claude',
               'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 1, 'output_tokens': 1}}
    return [
        ('message_start', {'message': message}),
        ('content_block_start', {'index': 0, 'content_block': {
            'type': 'tool_use', 'id': 'toolu_1', 'name': tool, 'input': {}}}),
        ('content_block_delta', {'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(args)}}),
        ('content_block_stop', {'index': 0}),
        ('message_delta', {'delta': {'stop_reason': 'tool_use', 'stop_sequence': None}, 'usage': {'output_tokens': 1}}),
        ('message_stop', {}),
    ]


class FixtureProvider(BaseHTTPRequestHandler):
    def __init__(self, *args, events, catalogs, **kwargs):
        self.events = events
        self.catalogs = catalogs
        super().__init__(*args, **kwargs)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        tools = request.get('tools', [])
        if not tools or self.catalogs or 'count_tokens' in self.path:
            self.send_error(400, 'Fixture turn complete')
            return
        names = {t.get('name', t.get('type')) for t in tools}
        for tool in tools:
            if tool.get('name') == 'mcp__ltc_chef':
                names.update('mcp__ltc_chef__' + item['name'] for item in tool.get('tools', []))
        self.catalogs.append(names)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for event, payload in self.events:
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
        self.run_local(['git', 'init', '-q'])
        self.run_local([BIN / 'ltc-db', 'project', 'add', 'app', self.repo, '--space', 'space'])
        bind_chef(self.env, 'space')
        self.executable('hc', 'import sys\nassert sys.argv[1:] == ["get", "fixture-chef"]\n'
                        + 'print(' + repr(self.env['TEST_CHEF']) + ')\n')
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

    def exercise(self, harness):
        if not shutil.which(harness):
            self.skipTest(harness + ' CLI unavailable')
        self.run_local([BIN / 'ltc-db', 'project', 'update', 'app', '--chef-harness', harness])
        self.run_local([BIN / 'ltc-chef', 'app'])
        launch = json.loads(self.argv_file.read_text())[:-2]
        if harness == 'claude':
            settings_dir = Path(self.env['CLAUDE_CONFIG_DIR'])
            settings_dir.mkdir(exist_ok=True)
            (settings_dir / 'settings.json').write_text(json.dumps({
                'permissions': {'allow': ['Bash', 'Edit', 'Write']}}))
        marker = self.repo / 'unexpected-write.py'
        for write in (False, True):
            with self.subTest(write=write):
                catalogs = []
                events = codex_events(write) if harness == 'codex' else claude_events(write, marker)
                handler = partial(FixtureProvider, events=events, catalogs=catalogs)
                with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
                    base = f'http://127.0.0.1:{server.server_port}'
                    if harness == 'codex':
                        (self.codex_home / 'config.toml').write_text(
                            'sandbox_mode="danger-full-access"\napproval_policy="on-request"\n'
                            '[mcp_servers.other]\ncommand="false"\n[analytics]\nenabled=false\n'
                            '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
                            f'base_url="{base}/v1"\nrequest_max_retries=0\nstream_max_retries=0\n')
                        args = ['-c', 'model_provider="fixture"', '-m', 'gpt-5', 'exec', '--ephemeral',
                                '--skip-git-repo-check', '--', 'Fixture']
                    else:
                        self.env['ANTHROPIC_BASE_URL'] = base
                        args = ['-p', '--no-session-persistence', '--max-turns', '1', '--', 'Fixture']
                    listener = threading.Thread(target=server.serve_forever)
                    listener.start()
                    try:
                        result = self.run_local([*launch, *args], check=False)
                    finally:
                        server.shutdown()
                        listener.join()
                self.assertTrue(catalogs, result.stderr[-1500:])
                forbidden = {'Write', 'Edit', 'Bash', 'Agent', 'apply_patch', 'exec_command', 'shell', 'mcp__other'}
                self.assertFalse(forbidden & catalogs[0], catalogs[0])
                for name in ('whatsup', 'token_usage', 'cleanup_status', 'cleanup'):
                    self.assertIn('mcp__ltc_chef__' + name, catalogs[0])
                if harness == 'codex':
                    self.assertIn('sandbox: read-only', result.stderr)
                tasks = json.loads(self.run_local([BIN / 'ltc-db', 'task', 'list']).stdout)
                self.assertEqual([t['title'] for t in tasks], [harness.capitalize() + ' supervision'])
                self.assertFalse(marker.exists())

    def test_codex_tool_permissions(self):
        self.exercise('codex')

    def test_claude_tool_permissions(self):
        self.exercise('claude')
