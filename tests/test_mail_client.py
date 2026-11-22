from contextlib import closing
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from chef_fixture import CHEF_GET, bind_chef

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(BIN))
from ltc_launch import ack_prompt
from ltc_mail_client import BrokerError, call, descriptor, encode_frame, read_frame
from ltc_mail_gateway import handle
from ltc_message_broker import Broker
from ltc_watch import schema


# Production verifies the gateway's OS UID. The fixture changes only that
# kernel observation because tests are forbidden to create other accounts.
CLIENT = """
import runpy, sys
sys.path.insert(0, sys.argv[1])
import ltc_mail_client
gateway_uid = int(sys.argv[2])
ltc_mail_client.peer_uid = lambda connection: gateway_uid
sys.argv[:] = sys.argv[3:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class MailClientTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / 'r.db'
        self.env = dict(os.environ, HC_SESSION='mail-fixture', HC_TERMINAL_ID='t-chef', LTC_DB=str(self.db),
                        PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        self.env.pop('HC_SOCKET', None)
        self.project = self.root / 'project'
        subprocess.run(['git', 'init', '-q', self.project], check=True, timeout=10)
        for args in (('project', 'add', 'app', self.project, '--space', 'space'),
                     ('project', 'add', 'ltc', ROOT, '--space', 'boss-space'),
                     ('task', 'add', 'app', 'First task'), ('task', 'add', 'app', 'Second task')):
            subprocess.run([BIN / 'ltc-db', *args], env=self.env, capture_output=True, check=True, timeout=10)
        bind_chef(self.env, 'space')
        self.boss_env = dict(self.env, HC_TERMINAL_ID='t-boss')
        bind_chef(self.boss_env, 'boss-space')
        hc = self.root / 'hc'
        hc.write_text('#!' + sys.executable + '\nimport os, sys\n' + CHEF_GET)
        hc.chmod(0o700)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            schema(conn)
            for task, terminal in ((1, 't-cook'), (2, 't-peer')):
                conn.execute("""INSERT INTO cook_runs (task_id,project_id,space,worktree,base,
                    terminal,hc_session,name,profile,launch_state)
                    VALUES (?,1,'space',?,'base',?,'mail-fixture','cook','dev','started')""",
                             (task, str(self.project), terminal))
        self.broker = Broker(self.root / 'mail.db')
        self.broker.initialize()
        self.credentials = {address: self.broker.activate(address, project, task_id=task, expected_generation=0)['credential']
                            for address, project, task in (('boss', 2, None), ('chef:1', 1, None),
                                                           ('cook:1', 1, 1), ('cook:2', 1, 2))}
        self.actor = 'chef:1'
        self.frames = []
        self.gateway_uid = os.geteuid() + 1
        self.socket = self.root / 's'
        fixture = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if not self.rfile.peek(1):
                    return
                frame = read_frame(self.rfile)
                fixture.frames.append(frame)
                reply = handle(fixture.broker, fixture.credentials[fixture.actor], frame)
                self.wfile.write(encode_frame(reply))

        server = socketserver.UnixStreamServer(str(self.socket), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        thread.start()

        def cleanup():
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            self.socket.unlink()
            self.assertFalse(thread.is_alive())

        self.addCleanup(cleanup)

    def configure(self, uid=None):
        descriptor(self.db).write_text(json.dumps({'socket': str(self.socket),
                                                   'uid': self.gateway_uid if uid is None else uid}))

    def run_tool(self, entry, *args, env=None, input=None):
        env = self.env if env is None else env
        return subprocess.run([sys.executable, '-I', '-B', '-c', CLIENT, BIN, str(self.gateway_uid),
                               BIN / entry, *args], env=env, input=input, capture_output=True, text=True, timeout=12)

    def rpc(self, method, params, *, boss=False, env=None):
        project, checkout, base_env = ('ltc', ROOT, self.boss_env) if boss else ('app', self.project, self.env)
        doc = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        child = self.run_tool('ltc_chef_tools.py', 'codex', str(self.db), project, str(checkout),
                              env=base_env if env is None else env, input=json.dumps(doc) + '\n')
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout)['result']

    def chef(self, name, *, boss=False, **args):
        response = self.rpc('tools/call', {'name': name, 'arguments': args}, boss=boss)
        self.assertFalse(response.get('isError'), response)
        return json.loads(response['content'][0]['text'])

    def cook(self, actor, *args, terminal=None, input=None):
        self.actor = actor
        addr = 't-cook' if actor == 'cook:1' else 't-peer'
        return self.run_tool('ltc-mailbox', '--db', str(self.db), *args,
                             env=dict(self.env, HC_TERMINAL_ID=terminal or addr), input=input)

    def test_unconfigured_tools_and_kernel_peer_uid_fail_closed(self):
        self.assertNotIn('ltc-mailbox', ack_prompt(ROOT, self.db, 'delivery'))
        off = {tool['name'] for tool in self.rpc('tools/list', {})['tools']}
        self.assertIn('send', off)
        self.assertNotIn('mail_send', off)
        self.configure(os.geteuid())
        with self.assertRaisesRegex(BrokerError, '^mail_isolation_unavailable$'):
            call(self.db, 'chef:1', {'operation': 'pending'})
        self.configure()
        with self.assertRaisesRegex(BrokerError, '^mail_gateway_identity_mismatch$'):
            call(self.db, 'chef:1', {'operation': 'pending'})
        self.assertEqual(self.frames, [])
        self.assertIn('ltc-mailbox', ack_prompt(ROOT, self.db, 'delivery'))
        on = {tool['name'] for tool in self.rpc('tools/list', {})['tools']}
        self.assertIn('mail_send', on)
        self.assertNotIn('send', on)
        response = self.rpc('tools/call', {'name': 'send', 'arguments': {'run_id': 1, 'message': 'old path'}})
        self.assertTrue(response['isError'])

    def test_mcp_cook_cli_and_registered_wait_round_trip(self):
        self.configure()
        sent = self.chef('mail_send', recipient='cook:1', request_key='chef-1', kind='information', body='Review this.')
        waiting = self.cook('cook:1', 'wait', '--seconds', '0')
        self.assertEqual(json.loads(waiting.stdout), {'mail_pending': True})
        delivery = json.loads(self.cook('cook:1', 'receive').stdout)
        self.assertEqual((delivery['id'], delivery['sender']), (sent['id'], 'chef:1'))
        receipt = self.cook('cook:1', 'acknowledge', sent['id'], delivery['receipt'])
        self.assertEqual(json.loads(receipt.stdout)['state'], 'acknowledged')

        self.cook('cook:1', 'send', 'cook:2', 'peer', input='Message for another task')
        peer = json.loads(self.cook('cook:2', 'receive').stdout)
        self.assertEqual(peer['body'], 'Message for another task')
        fake = self.cook('cook:2', 'receive', terminal='t-cook')
        self.assertEqual((fake.returncode, json.loads(fake.stdout)),
                         (1, {'error': 'mail_gateway_identity_mismatch'}))

        self.cook('cook:1', 'send', 'chef:1', 'cook-reply', input='Reply body')
        self.actor = 'chef:1'
        check = self.run_tool('ltc_wait.py', '--db', str(self.db), '--check', 'app')
        self.assertEqual(json.loads(check.stdout)['mail_pending'], True)
        self.assertNotIn('Reply body', check.stdout)
        self.assertEqual(self.chef('mail_wait', seconds=0), {'mail_pending': True})
        self.assertEqual(self.chef('mail_receive')['body'], 'Reply body')
        self.assertEqual(self.chef('mail_status', message_id=sent['id'])['state'], 'acknowledged')

    def test_boss_uses_verified_mcp_route(self):
        self.configure()
        self.actor = 'boss'
        sent = self.chef('mail_send', boss=True, recipient='chef:1', request_key='boss-to-chef',
                         kind='information', body='Review progress')
        self.actor = 'chef:1'
        message = self.chef('mail_receive')
        self.assertEqual((message['sender'], message['id']), ('boss', sent['id']))
