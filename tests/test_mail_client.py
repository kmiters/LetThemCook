from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from chef_fixture import bind_chef

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(BIN))
from ltc_launch import ack_prompt
from ltc_mail_client import COOK_WAIT_LIMIT, MAIL_WAIT_LIMIT
from ltc_message_binding import parent_pid
from ltc_watch import schema


class MailClientTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.db = self.project / 'r.db'
        self.env = dict(os.environ, HC_SESSION='mail-fixture', LTC_DB=str(self.db),
                        PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                        TERMINALS=str(self.root / 'terminals.json'))
        self.env.pop('HC_SOCKET', None)
        self.other = self.root / 'other'
        for path in (self.project, self.other):
            subprocess.run(['git', 'init', '-q', path], check=True, timeout=10)
        self.projects = {'app': (self.project, 't-chef'), 'other': (self.other, 't-other'), 'ltc': (ROOT, 't-boss')}
        terminal_data = {}
        for name, (path, terminal) in self.projects.items():
            space = name + '-space'
            self.command('ltc-db', 'project', 'add', name, path, '--space', space, check=True)
            chef_env = self.env | {'HC_TERMINAL_ID': terminal}
            bind_chef(chef_env, space)
            terminal_data[terminal] = dict(json.loads(chef_env['TEST_CHEF']), cwd=str(path), created_ms=100)
        for project, title in (('app', 'First task'), ('app', 'Second task'), ('other', 'Foreign task')):
            self.command('ltc-db', 'task', 'add', project, title, check=True)

        self.worktrees = {}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            schema(conn)
            token = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
            for task, project, space in ((1, 1, 'app-space'), (2, 1, 'app-space'), (3, 2, 'other-space')):
                terminal = f't-cook{task}'
                worktree = self.root / f'worktree-{task}'
                worktree.mkdir()
                self.worktrees[task] = worktree
                conn.execute("""INSERT INTO cook_runs (task_id,project_id,space,worktree,base,
                    terminal,hc_session,name,profile,launch_state)
                    VALUES (?,?,?,?,'base',?,'mail-fixture','cook','dev','started')""",
                             (task, project, space, str(worktree), terminal))
                terminal_data[terminal] = {'address': terminal, 'state': 'live', 'cwd': str(worktree), 'labels': {
                    'ltc.registry': token, 'ltc.run': str(task), 'ltc.task': str(task),
                    'ltc.project': str(project), 'herdr.space': space,
                }}

        self.terminal_file = Path(self.env['TERMINALS'])
        self.terminal_file.write_text(json.dumps(terminal_data))
        hc = self.root / 'hc'
        hc.write_text('#!' + sys.executable + '\nimport json, os, sys\nfrom pathlib import Path\n'
                      "assert sys.argv[1] == 'get'\n"
                      "terminal = json.loads(Path(os.environ['TERMINALS']).read_text())[sys.argv[2]]\n"
                      "terminal.setdefault('pid', os.getppid())\n"
                      "print(json.dumps(terminal))\n")
        hc.chmod(0o700)

    def command(self, entry, *args, env=None, cwd=None, body=None, check=False):
        return subprocess.run([BIN / entry, *args], env=self.env if env is None else env, cwd=cwd,
                              input=body, capture_output=True, text=True, timeout=15, check=check)

    def rpc(self, method, params, *, project='app', terminal=None):
        path, bound = self.projects[project]
        request = {'jsonrpc': '2.0', 'method': method, 'id': 1, 'params': params}
        child = subprocess.run([sys.executable, '-I', BIN / 'ltc_chef_tools.py', 'codex',
                                self.db, project, path], env=self.env | {'HC_TERMINAL_ID': terminal or bound},
                               input=json.dumps(request) + '\n', capture_output=True, text=True,
                               timeout=15, check=True)
        return json.loads(child.stdout)['result']

    def chef(self, name, *, project='app', **fields):
        response = self.rpc('tools/call', {'name': name, 'arguments': fields}, project=project)
        self.assertFalse(response.get('isError'), response)
        return json.loads(response['content'][0]['text'])

    def denied(self, name, *, project='app', terminal=None, **fields):
        response = self.rpc('tools/call', {'name': name, 'arguments': fields}, project=project, terminal=terminal)
        self.assertTrue(response.get('isError'), response)
        return response['content'][0]['text']

    def cook(self, run_id, *args, cwd=None, terminal=None, body=None, **kwargs):
        return self.command('ltc-mailbox', '--db', self.db, *args, body=body, check=False,
                            env=self.env | {'HC_TERMINAL_ID': terminal or f't-cook{run_id}', **kwargs},
                            cwd=self.worktrees[run_id] if cwd is None else cwd)

    def cook_ok(self, run_id, *args, **kwargs):
        result = self.cook(run_id, *args, **kwargs)
        self.assertEqual(result.returncode, 0, result)
        return json.loads(result.stdout)

    def test_normal_mail_routes_without_setup_and_durable_ack(self):
        self.assertIn('ltc-mailbox', ack_prompt(ROOT, self.db, 'delivery'))
        tools = {tool['name'] for tool in self.rpc('tools/list', {})['tools']}
        self.assertIn('mail_send', tools)
        self.assertNotIn('send', tools)
        self.assertFalse(self.db.with_name(self.db.name + '.mail').exists())
        self.assertEqual(self.chef('mail_wait', seconds=0), {'mail_pending': False})
        for private in ('r.db', 'r.db.mail/messages.sqlite'):
            self.assertIn('scoped registry and mailbox tools', self.denied('read_path', path=private))
        self.cook_ok(1, 'peers')
        self.cook_ok(2, 'peers')
        self.cook_ok(3, 'peers')
        self.assertEqual({row['address'] for row in self.cook_ok(1, 'peers')}, {'chef:1', 'cook:2'})
        refused = self.cook(1, 'send', 'cook:3', 'blocked', body='cross-project')
        self.assertEqual(json.loads(refused.stdout), {'error': 'route_unavailable'})

        sent = self.cook_ok(1, 'send', 'cook:2', 'peer', body='Message for another task')
        self.assertEqual(self.cook_ok(2, 'wait', '--seconds', '0'), {'mail_pending': True})
        delivery = self.cook_ok(2, 'receive')
        self.assertEqual((delivery['id'], delivery['sender'], delivery['body']),
                         (sent['id'], 'cook:1', 'Message for another task'))
        receipt = self.cook_ok(2, 'acknowledge', sent['id'], delivery['receipt'])
        self.assertEqual(receipt['state'], 'acknowledged')
        self.assertEqual(self.cook_ok(1, 'status', sent['id'])['attempts'], 1)
        self.assertEqual(self.cook_ok(1, 'send', 'cook:2', 'peer', body='Message for another task'), sent)

        self.cook_ok(1, 'send', 'chef:1', 'cook-reply', body='Private reply body')
        check = self.command('ltc-wait', '--db', self.db, '--check', 'app',
                             env=self.env | {'HC_TERMINAL_ID': 't-chef'}, check=True)
        self.assertTrue(json.loads(check.stdout)['mail_pending'])
        self.assertNotIn('Private reply body', check.stdout)
        received = self.chef('mail_receive')
        self.assertEqual(received['body'], 'Private reply body')
        self.assertEqual(self.chef('mail_acknowledge', message_id=received['id'],
                                   receipt=received['receipt'])['state'], 'acknowledged')

    def test_cook_wait_accepts_long_window_without_leasing_pending_mail(self):
        self.cook_ok(1, 'peers')
        sent = self.chef('mail_send', recipient='cook:1', request_key='long-wait',
                         kind='information', body='Ready')

        self.assertEqual(self.cook_ok(1, 'wait', '--seconds', str(COOK_WAIT_LIMIT)), {'mail_pending': True})
        self.assertEqual(self.chef('mail_status', message_id=sent['id'])['attempts'], 0)
        refused = self.cook(1, 'wait', '--seconds', str(COOK_WAIT_LIMIT + 1))
        self.assertEqual((refused.returncode, json.loads(refused.stdout)), (1, {'error': 'invalid_request'}))
        self.assertEqual(self.denied('mail_wait', seconds=MAIL_WAIT_LIMIT + 1), 'invalid_request')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS process lookup')
    def test_darwin_parent_lookup_uses_kernel_process_info(self):
        self.assertEqual(parent_pid(os.getpid()), os.getppid())

    def test_boss_cross_project_and_exact_operator_consent(self):
        for project in self.projects:
            self.chef('mail_peers', project=project)
        self.assertIn('boss', {row['address'] for row in self.chef('mail_peers')})
        self.assertEqual(self.denied('mail_send', recipient='boss', request_key='forged', kind='information',
                                     body='forged', sender='chef:2'), 'invalid_request')
        data = self.chef('mail_send', project='ltc', recipient='chef:1', request_key='coordination',
                         kind='information', body='Review progress')
        message = self.chef('mail_receive')
        self.assertEqual((message['sender'], message['id'], message['approved']), ('boss', data['id'], False))
        request = dict(recipient='chef:2', request_key='change', kind='change_request', body='Update README')
        self.assertEqual(self.denied('mail_send', **request), 'approval_required')
        approval = self.command('ltc-mail-approve', '--db', self.db, 'chef:1', 'chef:2', 'change',
                                body=request['body'], check=True)
        key = json.loads(approval.stdout)['approval_id']
        self.assertEqual(self.denied('mail_send', **(request | {'body': 'Different'}), approval_id=key),
                         'approval_required')
        sent = self.chef('mail_send', **request, approval_id=key)
        approved = self.chef('mail_receive', project='other')
        self.assertEqual((approved['id'], approved['approved'], approved['body']),
                         (sent['id'], True, request['body']))

    def test_endpoint_mismatch_and_lease_recovery_on_chef_rebind(self):
        self.assertEqual(self.denied('mail_wait', terminal='t-cook1', seconds=0), 'endpoint_unavailable')
        for args in ({'terminal': 't-cook2'}, {'HC_SOCKET': '/untrusted'}):
            self.assertEqual(json.loads(self.cook(1, 'peers', **args).stdout), {'error': 'endpoint_unavailable'})
        self.chef('mail_wait', seconds=0)
        self.cook_ok(1, 'send', 'chef:1', 'restart', body='Retained across restarts')
        before = self.chef('mail_receive')
        records = json.loads(self.terminal_file.read_text())
        records['t-chef']['created_ms'] = 200
        self.terminal_file.write_text(json.dumps(records))
        self.assertEqual(self.denied('mail_acknowledge', message_id=before['id'], receipt=before['receipt']),
                         'receipt_unavailable')
        after = self.chef('mail_receive')
        self.assertEqual((after['id'], after['attempt']), (before['id'], 2))

        # Even the right project, environment and labels are insufficient if
        # the supplied live PID is another local process.
        with subprocess.Popen(['/bin/sleep', '10']) as foreign:
            try:
                records['t-chef']['pid'] = foreign.pid
                records['t-cook1']['pid'] = foreign.pid
                self.terminal_file.write_text(json.dumps(records))
                self.assertEqual(self.denied('mail_wait', seconds=0), 'terminal_origin_mismatch')
                self.assertEqual(json.loads(self.cook(1, 'peers').stdout), {'error': 'terminal_origin_mismatch'})
            finally:
                foreign.terminate()
                foreign.wait(timeout=3)

    def test_core_lock_permission_error_has_safe_retry_hint(self):
        hc = self.root / 'hc'
        original = hc.read_text()
        for message, expected in (
            ('cannot open core lock: Operation not permitted (os error 1)', 'herdr_core_lock_access_denied'),
            ('another core failure', 'endpoint_unavailable'),
        ):
            with self.subTest(message=message):
                diagnostic = json.dumps({'error': {'kind': 'unavailable', 'message': message,
                                                   'hint': 'private state directory'}})
                hc.write_text(f'#!{sys.executable}\nimport sys\nprint({diagnostic!r}, file=sys.stderr)\nsys.exit(5)\n')
                result = self.cook(1, 'wait', '--seconds', '0')
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout), {'error': expected})
                self.assertNotIn('private state directory', result.stdout + result.stderr)
                self.assertEqual('harness approval flow' in result.stderr,
                                 expected == 'herdr_core_lock_access_denied')
        hc.write_text(original)
        self.assertEqual(self.cook_ok(1, 'wait', '--seconds', '0'), {'mail_pending': False})
