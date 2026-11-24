from contextlib import nullcontext
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
from ltc_mail_wake import CHEF_NOTICE, COOK_NOTICE, deliver
from ltc_mail_done import empty_composer, notify_cook
from ltc_watch_core import CoreError


class MailNoticeTest(TestCase):
    def test_complete_notices_are_single_posix_noops(self):
        for notice in (COOK_NOTICE, CHEF_NOTICE):
            with self.subTest(notice=notice):
                result = subprocess.run(['/bin/sh', '-c', notice], text=True, capture_output=True, timeout=3)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))

    def test_unavailable_done_guard_does_not_claim_or_send(self):
        broker = Mock()
        broker.wake_batches.return_value = [{'address': 'cook:1'}, {'address': 'cook:2'}]
        send = Mock()
        done = ('fixture', {'address': 't1', 'status': {'state': 'done'}}, COOK_NOTICE)

        with patch('ltc_mail_wake.target', side_effect=[done, ValueError('private diagnostic')]):
            result = deliver(None, broker, 1, 'registry', send, clock=lambda: 100)

        self.assertEqual(result, {'cook:1': 'done_guard_unavailable', 'cook:2': 'endpoint_unverified'})
        broker.claim_wake.assert_not_called()
        send.assert_not_called()

    def test_definite_refusal_and_ambiguous_result_keep_claim(self):
        errors = (
            (subprocess.CalledProcessError(10, ['hc'], stderr='{"error":{"kind":"status_mismatch"}}'),
             'guard_refused'),
            (CoreError('status_mismatch'), 'guard_refused'),
            (subprocess.TimeoutExpired(['hc'], 10), 'send_uncertain'),
            (subprocess.CalledProcessError(5, ['hc'], stderr='arbitrary diagnostic'), 'send_uncertain'),
        )
        for error, expected in errors:
            with self.subTest(error=error):
                broker = Mock()
                batch = {'address': 'cook:1'}
                broker.wake_batches.return_value = [batch]
                broker.claim_wake.return_value = True
                endpoint = ('fixture', {'address': 't1', 'status': {'state': 'idle'}}, COOK_NOTICE)

                with patch('ltc_mail_wake.target', return_value=endpoint):
                    result = deliver(None, broker, 1, 'registry', Mock(side_effect=error), clock=lambda: 100)

                self.assertEqual(result, {'cook:1': expected})
                broker.claim_wake.assert_called_once_with(1, 'registry', batch, 100)
                broker.retry_refused_wake.assert_not_called()

    def test_refusal_shortens_only_the_124_reservation(self):
        broker = Mock()
        batch = {'address': 'cook:1'}
        reservation = ('cook:1', 1, 8, 220)
        broker.wake_batches.return_value = [batch]
        broker.claim_wake.return_value = reservation
        endpoint = ('fixture', {'address': 't1', 'status': {'state': 'idle'}}, COOK_NOTICE)
        refused = subprocess.CalledProcessError(10, ['hc'], stderr='{"error":{"kind":"status_mismatch"}}')
        with patch('ltc_mail_wake.target', return_value=endpoint):
            result = deliver(None, broker, 1, 'registry', Mock(side_effect=refused), clock=lambda: 100)
        self.assertEqual(result, {'cook:1': 'guard_refused'})
        broker.retry_refused_wake.assert_called_once_with(reservation, 100)


class DoneMailNoticeTest(TestCase):
    def capture(self, *lines):
        return {'how': 'screen', 'complete': True, 'text': '\n'.join(lines)}

    def codex(self, composer='› Ask Codex to do anything', footer='← for agents · ? for shortcuts'):
        return self.capture('Previous turn', '', composer, '', 'model · /tmp', footer)

    def test_known_empty_composers_and_unknown_or_filled_views(self):
        terminal = {'cols': 80}
        border = '─' * terminal['cols']
        layouts = (
            ('codex', self.codex(), self.codex('› unfinished')),
            ('claude-code', self.capture(border, '❯\xa0', border, '⏸ manual mode on · ? for shortcuts'),
             self.capture(border, '❯\xa0unfinished', border, '⏸ manual mode on · ? for shortcuts')),
            ('pi', self.capture(border, '', border, '~/test (main)', '0.3%/128k fixture'),
             self.capture(border, 'unfinished', border, '~/test (main)', '0.3%/128k fixture')),
        )
        for app, empty, filled in layouts:
            with self.subTest(app=app):
                self.assertTrue(empty_composer(app, terminal, empty))
                self.assertFalse(empty_composer(app, terminal, filled))
                self.assertFalse(empty_composer(app, terminal, empty | {'complete': False}))
                self.assertFalse(empty_composer(app, terminal, empty | {'how': 'saved'}))
        self.assertFalse(empty_composer('codex', terminal, self.codex(footer='user typing')))
        self.assertFalse(empty_composer('unknown', terminal, self.codex()))

    def fixture(self):
        cwd = str(Path.cwd())
        endpoint = {'address': 't1', 'pid': 42, 'created_ms': 200, 'status_ms': 300, 'turn': 1, 'cols': 80,
                    'cwd': cwd, 'argv': ['/opt/bin/codex'], 'state': 'live',
                    'status': {'app': 'codex', 'state': 'done'}}
        return {'harness': 'codex', 'worktree': cwd}, endpoint

    def test_done_refuses_a_different_registered_harness_or_foreground_process(self):
        run, endpoint = self.fixture()
        for registered, current in ((run | {'harness': 'pi'}, endpoint),
                                    (run, endpoint | {'foreground': {'pid': 99}})):
            with self.subTest(registered=registered, current=current):
                core = Mock()
                claim = Mock()
                with (patch('ltc_mail_done.existing_core', return_value=nullcontext(core)),
                      patch('ltc_mail_done.cook_endpoint', return_value=(registered, current))):
                    self.assertEqual(notify_cook(None, 'cook:1', 'fixture', current, claim), 'endpoint_unverified')
                core.request.assert_not_called()
                claim.assert_not_called()

    def test_done_submits_the_fixed_notice_once_only_after_claim(self):
        run, endpoint = self.fixture()
        core = Mock()
        core.get.return_value = endpoint
        core.request.side_effect = [self.codex(), self.codex(), {'status': 'done', 'started': True}]
        claim = Mock(return_value=True)
        with (patch('ltc_mail_done.existing_core', return_value=nullcontext(core)),
              patch('ltc_mail_done.cook_endpoint', return_value=(run, endpoint))):
            self.assertIsNone(notify_cook(None, 'cook:1', 'fixture', endpoint, claim))
        claim.assert_called_once_with()
        self.assertEqual(core.request.call_count, 3)
        core.request.assert_called_with('terminal.send', {'terminal': 't1', 'text': COOK_NOTICE}, timeout=10)

    def test_idle_reported_while_drafting_is_rechecked_without_claiming(self):
        run, endpoint = self.fixture()
        endpoint['status'] = {'app': 'codex', 'state': 'idle'}
        core = Mock()
        core.request.return_value = self.codex('› user draft')
        claim = Mock()
        with (patch('ltc_mail_done.existing_core', return_value=nullcontext(core)),
              patch('ltc_mail_done.cook_endpoint', return_value=(run, endpoint))):
            self.assertEqual(notify_cook(None, 'cook:1', 'fixture', endpoint, claim), 'composer_unverified')
        claim.assert_not_called()
        core.request.assert_called_once_with('terminal.read', {'terminal': 't1', 'lines': 0})

    def test_draft_and_endpoint_changes_after_claim_refuse_before_input(self):
        run, endpoint = self.fixture()
        cases = (
            (self.codex('› unfinished'), endpoint, 'composer_unverified'),
            (self.codex(), endpoint | {'pid': 43}, 'endpoint_changed'),
            (self.codex(), endpoint | {'status': {'app': 'codex', 'state': 'working'}}, 'endpoint_changed'),
        )
        for screen, changed, expected in cases:
            with self.subTest(expected=expected):
                core = Mock()
                core.get.return_value = endpoint
                core.request.side_effect = [self.codex(), screen]
                claim = Mock(return_value=True)
                with (patch('ltc_mail_done.existing_core', return_value=nullcontext(core)),
                      patch('ltc_mail_done.cook_endpoint', side_effect=[(run, endpoint), (run, changed)])):
                    self.assertEqual(notify_cook(None, 'cook:1', 'fixture', endpoint, claim),
                                     expected)
                claim.assert_called_once_with()
                self.assertEqual([call.args[0] for call in core.request.call_args_list], ['terminal.read'] * 2)

    def test_submit_timeout_is_uncertain_after_one_attempt(self):
        run, endpoint = self.fixture()
        core = Mock()
        core.get.return_value = endpoint
        core.request.side_effect = [self.codex(), self.codex(), TimeoutError()]
        claim = Mock(return_value=True)
        with (patch('ltc_mail_done.existing_core', return_value=nullcontext(core)),
              patch('ltc_mail_done.cook_endpoint', return_value=(run, endpoint))):
            self.assertEqual(notify_cook(None, 'cook:1', 'fixture', endpoint, claim),
                             'send_uncertain')
        self.assertEqual(core.request.call_count, 3)
        claim.assert_called_once_with()
