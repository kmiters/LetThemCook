from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from chef_fixture import bind_chef as register_chef

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from ltc_message_binding import bind_chef, bind_cook
from ltc_message_broker import APPROVAL_SECONDS, Broker, BrokerError, LEASE_SECONDS, WAKE_RETRY_SECONDS
from ltc_mail_wake import COOK_NOTICE, deliver


class Mailboxes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'mail.sqlite'
        self.broker = Broker(self.path)
        self.broker.initialize()

    def activate(self, address, project, task=None):
        return self.broker.activate(address, project, task_id=task, expected_generation=0)['credential']

    def cli(self, credential, operation, /, **kwargs):
        return subprocess.run([ROOT / 'bin/ltc-message', '--db', self.path], capture_output=True,
                              text=True, input=json.dumps({'credential': credential, 'request': {
                                  'operation': operation, **kwargs}}), timeout=10)


class BrokerTest(Mailboxes):
    def setUp(self):
        super().setUp()
        self.boss = self.activate('boss', 1)
        self.chef = self.activate('chef:2', 2)
        self.other = self.activate('chef:3', 3)
        self.cook = self.activate('cook:10', 2, 20)
        self.peer = self.activate('cook:11', 2, 20)
        self.other_task = self.activate('cook:12', 2, 21)
        self.foreign_cook = self.activate('cook:13', 3, 22)
        self.boss_cook = self.activate('cook:14', 1, 23)

    def test_wake_claim_groups_mail_and_survives_restart(self):
        broker = self.broker
        token = 'fixture registry'
        broker.bind_registry(token)
        sent = [broker.send(self.chef, 'cook:10', str(i), 'information', 'Fixture') for i in range(3)]
        self.assertEqual(broker.send(self.chef, 'cook:10', '1', 'information', 'Fixture'), sent[1])
        self.assertFalse(broker.wake_batches(3, token, 100))
        self.assertFalse(broker.wake_batches(2, 'wrong registry', 100))
        batch, = broker.wake_batches(2, token, 100)
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(lambda _: broker.claim_wake(2, token, batch, 100), range(12)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

        restarted = Broker(self.path)
        restarted.initialize()
        self.assertEqual(restarted.wake_batches(2, token, 100 + WAKE_RETRY_SECONDS - 1), [])
        self.assertEqual(restarted.wake_batches(2, token, 100 + WAKE_RETRY_SECONDS), [batch])
        self.assertFalse(restarted.claim_wake(2, token, batch, 101))

        for item in sent:
            message = restarted.receive(self.cook)
            self.assertEqual(message['id'], item['id'])
            restarted.acknowledge(self.cook, message['id'], message['receipt'])
        self.assertFalse(restarted.claim_wake(2, token, batch, 100 + WAKE_RETRY_SECONDS))
        restarted.send(self.chef, 'cook:10', 'new', 'information', 'New batch')
        new, = restarted.wake_batches(2, token, 101)
        self.assertGreater(new['through_sequence'], batch['through_sequence'])

    def test_wake_rechecks_generation_leases_and_acknowledgments(self):
        broker = self.broker
        token = 'fixture registry'
        broker.bind_registry(token)
        broker.send(self.chef, 'cook:10', 'first', 'information', 'Fixture')
        stale, = broker.wake_batches(2, token, 100)
        with patch('ltc_message_broker.time.time', return_value=100):
            broker.receive(self.cook)
        self.assertFalse(broker.claim_wake(2, token, stale, 100))
        self.assertEqual(broker.wake_batches(2, token, 100 + LEASE_SECONDS), [stale])
        self.assertTrue(broker.claim_wake(2, token, stale, 100 + LEASE_SECONDS))
        broker.activate('cook:10', 2, task_id=20, expected_generation=stale['generation'])
        rebound, = broker.wake_batches(2, token, 101)
        self.assertGreater(rebound['generation'], stale['generation'])
        self.assertFalse(broker.claim_wake(2, token, stale, 101))
        self.assertTrue(broker.claim_wake(2, token, rebound, 101))

    def test_wake_retries_uncertain_herdr_result_after_restart(self):
        token = 'fixture registry'
        self.broker.bind_registry(token)
        self.broker.send(self.chef, 'cook:10', 'retry', 'information', 'Private fixture body')
        status = {'state': 'done'}
        endpoint = ('fixture', {'address': 't1', 'status': status}, COOK_NOTICE)

        calls = []

        def send(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])

        with patch('ltc_mail_wake.target', return_value=endpoint):
            deliver(None, self.broker, 2, token, send, clock=lambda: 99)
            self.assertEqual(calls, [])
            self.assertTrue(self.broker.pending(self.cook))
            status['state'] = 'idle'
            deliver(None, self.broker, 2, token, send, clock=lambda: 100)
            restarted = Broker(self.path)
            deliver(None, restarted, 2, token, send, clock=lambda: 101)
            self.assertEqual(len(calls), 1)
            deliver(None, restarted, 2, token, send, clock=lambda: 100 + WAKE_RETRY_SECONDS)
        self.assertEqual(calls, [('fixture', 'send', '--if', 'idle', 't1', COOK_NOTICE)] * 2)
        self.assertTrue(restarted.pending(self.cook))

    def test_allowed_and_disallowed_routes(self):
        allowed = ((self.cook, 'chef:2'), (self.chef, 'cook:10'), (self.cook, 'cook:11'),
                   (self.chef, 'chef:3'), (self.boss, 'chef:2'), (self.chef, 'boss'),
                   (self.boss_cook, 'boss'))
        for i, (credential, target) in enumerate(allowed):
            with self.subTest(target=target):
                self.broker.send(credential, target, str(i), 'information', 'Bounded scope')
        denied = ((self.cook, 'chef:3'), (self.cook, 'boss'), (self.cook, 'cook:13'),
                  (self.foreign_cook, 'cook:10'), (self.boss, 'cook:10'), (self.chef, 'cook:13'),
                  (self.cook, 'cook:10'), (self.cook, 'chef:99'))
        for i, (credential, target) in enumerate(denied):
            with self.subTest(target=target), self.assertRaisesRegex(BrokerError, '^route_unavailable$'):
                self.broker.send(credential, target, f'denied-{i}', 'information', 'No route')

    def test_cooks_on_different_tasks_exchange_messages_within_project(self):
        for sender, recipient, sender_address, recipient_address in (
            (self.cook, self.other_task, 'cook:10', 'cook:12'),
            (self.other_task, self.cook, 'cook:12', 'cook:10'),
        ):
            sent = self.broker.send(sender, recipient_address, 'peer', 'information', 'Project question')
            self.assertIsNone(self.broker.receive(self.foreign_cook))
            delivery = self.broker.receive(recipient)
            self.assertEqual((delivery['id'], delivery['sender']), (sent['id'], sender_address))
            self.broker.acknowledge(recipient, delivery['id'], delivery['receipt'])
            self.assertEqual(self.broker.status(sender, sent['id'])['state'], 'acknowledged')

    def test_spoofing_and_recipient_privacy(self):
        valid = dict(recipient='chef:2', request_key='test', kind='information', body='Private body')
        for field in ('sender', 'project_id', 'task_id', 'member_id', 'workspace', 'credential', 'db'):
            result = self.cli(self.cook, 'send', **valid, **{field: 'spoofed'})
            self.assertEqual((result.returncode, json.loads(result.stdout)), (1, {'error': 'invalid_request'}))
        self.assertEqual(json.loads(self.cli('a' * 64, 'send', **valid).stdout), {'error': 'unauthorized'})
        for operation in ('activate', 'approve_change', 'generation', 'revoke'):
            self.assertEqual(json.loads(self.cli(self.boss, operation).stdout), {'error': 'invalid_request'})

        message_id = json.loads(self.cli(self.cook, 'send', **valid).stdout)['result']['id']
        message = self.broker.receive(self.chef)
        self.assertEqual(message['sender'], 'cook:10')
        self.assertEqual(message['sender_project'], 2)
        self.assertEqual(message['body'], 'Private body')
        for token in (self.other, self.peer, self.other_task, self.cook):
            self.assertIsNone(self.broker.receive(token))
            with self.assertRaisesRegex(BrokerError, '^receipt_unavailable$'):
                self.broker.acknowledge(token, message_id, message['receipt'])
        with self.assertRaisesRegex(BrokerError, '^message_unavailable$'):
            self.broker.status(self.other, message_id)

    def test_cross_project_change_requires_exact_expiring_consent(self):
        send = self.broker.send
        body = 'Modify settings.toml in project 3 and run its tests'
        with patch('ltc_message_broker.time.time', return_value=100):
            approval = self.broker.approve_change('chef:2', 'chef:3', 'req', body)
            for token, target, key, text, consent in (
                (self.chef, 'chef:3', 'req', body, None),
                (self.chef, 'chef:3', 'req', body + '.', approval),
                (self.chef, 'chef:3', 'other-key', body, approval),
                (self.chef, 'boss', 'req', body, approval),
                (self.boss, 'chef:3', 'req', body, approval),
            ):
                with self.assertRaisesRegex(BrokerError, '^approval_required$'):
                    send(token, target, key, 'change_request', text, approval_id=consent)
            with self.assertRaisesRegex(BrokerError, '^approval_not_applicable$'):
                send(self.chef, 'chef:3', 'req', 'information', body, approval_id=approval)
            self.assertIsNone(self.broker.receive(self.other))
            expired = self.broker.approve_change('chef:2', 'chef:3', 'expired', body)
            result = send(self.chef, 'chef:3', 'req', 'change_request', body, approval_id=approval)
        with patch('ltc_message_broker.time.time', return_value=100 + APPROVAL_SECONDS):
            with self.assertRaisesRegex(BrokerError, '^approval_required$'):
                send(self.chef, 'chef:3', 'expired', 'change_request', body, approval_id=expired)
            self.assertEqual(send(self.chef, 'chef:3', 'req', 'change_request', body, approval_id=approval), result)
            message = self.broker.receive(self.other)
        self.assertTrue(message['approved'])
        self.assertEqual((message['sender_project'], message['recipient_project']), (2, 3))
        self.assertEqual(message['body'], body)
        self.assertNotIn('approval_id', message)

    def test_concurrent_duplicate_sends_and_exclusive_claim(self):
        def send(_):
            return self.broker.send(self.cook, 'chef:2', 'retry', 'information', 'Hello')['id']

        def receive(_):
            return self.broker.receive(self.chef)

        with ThreadPoolExecutor(max_workers=8) as executor:
            ids = set(executor.map(send, range(16)))
            deliveries = [delivery for delivery in executor.map(receive, range(16)) if delivery]
        self.assertEqual(len(ids), 1)
        self.assertEqual(len(deliveries), 1)
        self.assertIn(deliveries[0]['id'], ids)
        with self.assertRaisesRegex(BrokerError, '^idempotency_conflict$'):
            self.broker.send(self.cook, 'chef:2', 'retry', 'information', 'Altered')
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(dict(conn.execute('SELECT kind,count(*) FROM events GROUP BY kind'))['queued'], 1)

    def test_abandoned_lease_recovers_and_ack_is_idempotent(self):
        with patch('ltc_message_broker.time.time', return_value=100):
            sent = self.broker.send(self.chef, 'cook:10', 'req', 'information', 'Read me')
            self.assertEqual(self.broker.status(self.chef, sent['id'])['state'], 'queued')
            first = self.broker.receive(self.cook)
            self.assertEqual(self.broker.status(self.chef, sent['id'])['state'], 'leased')
            self.assertIsNone(Broker(self.path).receive(self.cook))
        with patch('ltc_message_broker.time.time', return_value=100 + LEASE_SECONDS):
            reopened = Broker(self.path)
            self.assertEqual(reopened.status(self.chef, sent['id'])['state'], 'queued')
            with self.assertRaisesRegex(BrokerError, '^receipt_unavailable$'):
                reopened.acknowledge(self.cook, first['id'], first['receipt'])
            second = reopened.receive(self.cook)
            self.assertEqual(second['id'], first['id'])
            self.assertEqual(second['attempt'], 2)
            with self.assertRaisesRegex(BrokerError, '^receipt_unavailable$'):
                reopened.acknowledge(self.cook, first['id'], first['receipt'])
            receipt = reopened.acknowledge(self.cook, second['id'], second['receipt'])
            self.assertEqual(reopened.acknowledge(self.cook, second['id'], second['receipt']), receipt)
            self.assertIsNone(reopened.receive(self.cook))
            self.assertEqual(reopened.status(self.chef, sent['id'])['state'], 'acknowledged')

    def test_rotation_cancels_stale_capability_lease_and_lifecycle_write(self):
        self.broker.send(self.cook, 'chef:2', 'rotation', 'information', 'Keep through restart')
        first = self.broker.receive(self.chef)
        self.broker.revoke('chef:2', expected_generation=1)
        self.broker.revoke('chef:2', expected_generation=1)
        with self.assertRaisesRegex(BrokerError, '^identity_conflict$'):
            self.broker.activate('chef:2', 2, expected_generation=1)
        with self.assertRaisesRegex(BrokerError, '^unauthorized$'):
            self.broker.receive(self.chef)
        generation = self.broker.generation('chef:2')
        recovered = self.broker.activate('chef:2', 2, expected_generation=generation)['credential']
        second = self.broker.receive(recovered)
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['attempt'], 2)
        with self.assertRaisesRegex(BrokerError, '^receipt_unavailable$'):
            self.broker.acknowledge(recovered, first['id'], first['receipt'])
        with self.assertRaisesRegex(BrokerError, '^identity_conflict$'):
            self.broker.activate('cook:10', 3, task_id=20, expected_generation=1)
        with self.assertRaisesRegex(BrokerError, '^identity_conflict$'):
            self.activate('chef:1', 1)

    def test_process_exit_rolls_back_queue_and_consumed_approval(self):
        body = 'Exact approved scope'
        approval = self.broker.approve_change('chef:2', 'chef:3', 'req', body)
        script = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from ltc_message_broker import Broker, dispatch
envelope = json.load(sys.stdin)
broker = Broker(sys.argv[2])
broker.event = lambda *args, **kwargs: os._exit(87)
dispatch(broker, envelope['credential'], envelope['request'])
"""
        args = dict(recipient='chef:3', request_key='req', kind='change_request', body=body, approval_id=approval)
        crash = subprocess.run([sys.executable, '-c', script, ROOT / 'bin', self.path], input=json.dumps({
            'credential': self.chef, 'request': dict(operation='send', **args)}), text=True, timeout=10)
        self.assertEqual(crash.returncode, 87)
        self.assertIsNone(self.broker.receive(self.other))
        sent = self.cli(self.chef, 'send', **args)
        self.assertEqual(sent.returncode, 0, sent)
        self.assertEqual(self.cli(self.chef, 'send', **args).stdout, sent.stdout)

    def test_event_log_has_metadata_without_content_or_credentials(self):
        payload = 'example sensitive body marker'
        key = 'private-key-marker'
        consent = self.broker.approve_change('chef:2', 'chef:3', key, payload)
        self.broker.send(self.chef, 'chef:3', key, 'change_request', payload, approval_id=consent)
        message = self.broker.receive(self.other)
        self.broker.acknowledge(self.other, message['id'], message['receipt'])
        with closing(sqlite3.connect(self.path)) as conn:
            events = conn.execute('SELECT * FROM events').fetchall()
            self.assertEqual([row[2] for row in events[-4:]], ['approved', 'queued', 'leased', 'acknowledged'])
            snapshot = '\n'.join(conn.iterdump())
        for secret in (self.chef, self.other, message['receipt']):
            self.assertNotIn(secret, snapshot)
        for field in (payload, key, self.chef, self.other, message['receipt']):
            self.assertNotIn(field, repr(events))


class StorageAndBindingTest(Mailboxes):
    def test_initial_version_and_non_destructive_schema_refusal(self):
        self.broker.initialize()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
            conn.execute('PRAGMA user_version=99')
        with self.assertRaisesRegex(BrokerError, '^unsupported_schema$'):
            self.broker.initialize()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 99)
        legacy = self.root / 'legacy.sqlite'
        with closing(sqlite3.connect(legacy)) as conn, conn:
            conn.execute('CREATE TABLE projects(id)')
        legacy.chmod(0o600)
        before = legacy.read_bytes()
        with self.assertRaisesRegex(BrokerError, '^unsupported_schema$'):
            Broker(legacy).initialize()
        self.assertEqual(legacy.read_bytes(), before)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(BrokerError, '^unsafe_storage$'):
            self.broker.initialize()

    def test_registry_pin_rejects_other_registry(self):
        self.broker.bind_registry('first synthetic registry identity')
        self.broker.bind_registry('first synthetic registry identity')
        with self.assertRaisesRegex(BrokerError, '^registry_conflict$'):
            self.broker.bind_registry('second synthetic registry identity')

    def test_real_registry_and_live_endpoint_adapters(self):
        registry = self.root / 'registry.sqlite'
        checkout = self.root.resolve() / 'project'
        checkout.mkdir()
        for member in ('frontend', 'backend'):
            subprocess.run(['git', 'init', '-q', checkout / member], check=True, timeout=10)
        env = dict(os.environ, LTC_DB=str(registry), HC_TERMINAL_ID='t-chef', HC_SESSION='unit',
                   PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        env.pop('HC_SOCKET', None)
        for args in (('project', 'add', 'app', checkout, '--space', 'space',
                      '--member', 'frontend', '--member', 'backend'),
                     ('task', 'add', 'app', 'Frontend task', '--member', 'frontend'),
                     ('task', 'add', 'app', 'Backend task', '--member', 'backend')):
            subprocess.run([ROOT / 'bin/ltc-db', *args], env=env, capture_output=True, check=True, timeout=10)
        register_chef(env, 'space')
        with closing(sqlite3.connect(registry)) as conn, conn:
            token = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
            for task, member, terminal in ((1, 'frontend', 't-cook'), (2, 'backend', 't-peer')):
                member_id = conn.execute('SELECT member_id FROM tasks WHERE id=?', (task,)).fetchone()[0]
                worktree = checkout / member / '.letthemcook' / 'worktrees' / f'task-{task}'
                conn.execute("""INSERT INTO cook_runs
                    (task_id,project_id,member_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                    VALUES (?,1,?,'space',?,'base',?,'unit','cook','dev','started')""",
                             (task, member_id, str(worktree), terminal))
                env[terminal] = json.dumps({'address': terminal, 'state': 'live', 'labels': {
                    'ltc.registry': token, 'ltc.run': str(task), 'ltc.task': str(task),
                    'ltc.project': '1', 'herdr.space': 'space', 'ltc.member': str(member_id),
                }})
        hc = self.root / 'hc'
        hc.write_text("""#!/usr/bin/env python3
import os, sys
lookups = {'t-chef': 'TEST_CHEF', 't-cook': 't-cook', 't-peer': 't-peer'}
if sys.argv[1] == 'get' and sys.argv[2] in lookups:
    print(os.environ[lookups[sys.argv[2]]])
else:
    sys.exit(3)
""")
        hc.chmod(0o700)
        with patch.dict(os.environ, env, clear=True):
            chef = bind_chef(self.broker, registry, 1, checkout, expected_generation=0)
            with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                bind_cook(self.broker, registry, 1, expected_generation=0)
            os.environ['HC_TERMINAL_ID'] = 't-cook'
            cook = bind_cook(self.broker, registry, 1, expected_generation=0)
            peer_request = dict(operation='send', recipient='cook:2', request_key='peer',
                                kind='information', body='Question about the backend task')
            with self.assertRaisesRegex(BrokerError, '^route_unavailable$'):
                cook(peer_request)
            os.environ['HC_TERMINAL_ID'] = 't-peer'
            spoof = json.loads(os.environ['t-peer'])
            spoof['labels']['ltc.member'] = json.loads(os.environ['t-cook'])['labels']['ltc.member']
            with patch.dict(os.environ, {'t-peer': json.dumps(spoof)}):
                with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                    bind_cook(self.broker, registry, 2, expected_generation=0)
            peer = bind_cook(self.broker, registry, 2, expected_generation=0)
            os.environ['HC_TERMINAL_ID'] = 't-cook'
            peer_sent = cook(peer_request)
            os.environ['HC_TERMINAL_ID'] = 't-peer'
            delivery = peer({'operation': 'receive'})
            self.assertEqual((delivery['id'], delivery['sender'], delivery['body']),
                             (peer_sent['id'], 'cook:1', peer_request['body']))
            peer(dict(operation='acknowledge', message_id=delivery['id'], receipt=delivery['receipt']))
            with closing(sqlite3.connect(registry)) as conn, conn:
                conn.execute('UPDATE cook_runs SET worktree=(SELECT worktree FROM cook_runs WHERE id=1) WHERE id=2')
            with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                peer({'operation': 'receive'})
            os.environ['HC_TERMINAL_ID'] = 't-cook'
            self.assertEqual(cook(dict(operation='status', message_id=peer_sent['id']))['state'], 'acknowledged')
            sent = cook(dict(operation='send', recipient='chef:1', request_key='hello',
                             kind='information', body='Message from verified Cook'))
            os.environ['HC_TERMINAL_ID'] = 't-chef'
            received = chef({'operation': 'receive'})
            self.assertEqual((received['sender'], received['id']), ('cook:1', sent['id']))
            chef(dict(operation='acknowledge', message_id=received['id'], receipt=received['receipt']))
            with closing(sqlite3.connect(registry)) as conn, conn:
                conn.execute("UPDATE watch_targets SET chef='other'")
            with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                chef({'operation': 'receive'})
            os.environ['HC_TERMINAL_ID'] = 't-cook'
            self.assertEqual(cook(dict(operation='status', message_id=sent['id']))['state'], 'acknowledged')
            with closing(sqlite3.connect(registry)) as conn, conn:
                conn.execute('''INSERT INTO cook_runs
                    (task_id,project_id,member_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                    SELECT task_id,project_id,member_id,space,worktree,base,terminal,hc_session,'resumed',profile,launch_state
                    FROM cook_runs WHERE id=1''')
            with self.assertRaisesRegex(BrokerError, '^endpoint_unavailable$'):
                cook({'operation': 'receive'})
