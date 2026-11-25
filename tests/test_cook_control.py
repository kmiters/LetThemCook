import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from chef_fixture import bind_chef

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from ltc_launch import Conflict, lookup, reserve, setup, task_lock, terminal_receipt, update
from ltc_registry import ensure_reports
from ltc_services import service_db
from ltc_worktree import (ORIGIN_MARKER, RETAINED_AMENDMENTS, WEEK, directory_identity, git_dir,
                          project_identity, record_creation)

WEEK_NS = WEEK * 10**9


class LegacyFenceSchemaTest(unittest.TestCase):
    def test_prerequisites_upgrade_registry_before_installing_review_guards(self):
        from ltc_cook_control import ensure_fence_prerequisites
        from ltc_lavish_inbox import verify_cook_close
        from ltc_operation_fence import install

        with sqlite3.connect(':memory:') as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript('''
                CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, path TEXT, space TEXT);
                CREATE TABLE tasks (id INTEGER PRIMARY KEY, project_id INTEGER, status TEXT);
                CREATE TABLE cook_runs (id INTEGER PRIMARY KEY, task_id INTEGER, project_id INTEGER,
                    space TEXT, worktree TEXT, base TEXT, terminal TEXT, hc_session TEXT, name TEXT,
                    profile TEXT, launch_state TEXT);
                INSERT INTO projects VALUES (1, 'old', '/project', 'sp1');
                INSERT INTO tasks VALUES (1, 1, 'done');
                INSERT INTO cook_runs VALUES (1, 1, 1, 'sp1', '/worktree', 'base',
                    'terminal', 'session', 'name', 'default', 'started');
                CREATE TABLE cleanup_intents (operation TEXT, run_id INTEGER, identity TEXT, evidence TEXT,
                    PRIMARY KEY(operation,run_id));
            ''')
            ensure_fence_prerequisites(conn)
            run = dict(conn.execute('SELECT * FROM cook_runs WHERE id=1').fetchone())
            verify_cook_close(conn, run)
            conn.execute("INSERT INTO cleanup_intents VALUES ('close',1,'{}','{}')")
            install(conn)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")


class CookControlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'registry.sqlite'
        project = self.root / 'project'
        self.project = project.resolve()
        project.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(project)], check=True)
        subprocess.run(['git', '-C', str(project), 'config', 'user.name', 'Test'], check=True)
        subprocess.run(['git', '-C', str(project), 'config', 'user.email', 'test@example.invalid'], check=True)
        (project / 'file').write_text('base')
        subprocess.run(['git', '-C', str(project), 'add', 'file'], check=True)
        subprocess.run(['git', '-C', str(project), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(['git', '-C', str(project), 'rev-parse', 'HEAD'], text=True, capture_output=True, check=True).stdout.strip()
        self.worktree = (self.root / 'worktree').resolve()
        subprocess.run(['git', '-C', str(project), 'worktree', 'add', '--detach', str(self.worktree)], capture_output=True, check=True)
        base_env = dict(os.environ, LTC_DB=str(self.db))
        subprocess.run([str(ROOT / 'bin/ltc-db'), 'project', 'add', 'app', str(project), '--space', 'sp1'], env=base_env, capture_output=True, check=True)
        subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'task'], env=base_env, capture_output=True, check=True)
        with sqlite3.connect(self.db) as conn:
            token = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
            conn.execute("INSERT INTO cook_runs (task_id, project_id, space, worktree, base, terminal, hc_session, name, profile, launch_state) VALUES (1, 1, 'sp1', ?, ?, 't1', 'my-session', 'task-1', 'default', 'started')", (str(self.worktree), base))
            record_creation(conn, 1, self.worktree)
            self.created = conn.execute('SELECT created_at FROM worktree_origins').fetchone()[0]
        self.labels = {'ltc.registry': token, 'ltc.run': '1', 'ltc.task': '1', 'ltc.project': '1', 'herdr.space': 'sp1'}
        self.state = self.root / 'state'
        self.state.write_text(json.dumps({'address': 't1', 'state': 'live', 'status': {'state': 'idle'}, 'labels': self.labels}))
        hc = self.root / 'hc'
        hc.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ.get('STATE_' + sys.argv[2], os.environ['STATE']))
log = Path(os.environ['LOG'])
with log.open('a') as f: f.write(json.dumps({'args':sys.argv[1:], 'session':os.environ.get('HC_SESSION'), 'socket':os.environ.get('HC_SOCKET')}) + '\\n')
if sys.argv[1] == 'get':
    if os.environ.get('PAUSE_GET'):
        import time
        pause = Path(os.environ['PAUSE_GET'])
        marker = pause.with_suffix('.seen')
        if not marker.exists():
            marker.touch(); pause.touch()
            for _ in range(200):
                if not pause.exists(): break
                time.sleep(.02)
    if sys.argv[2] == 'chef' and os.environ.get('TEST_CHEF'):
        print(os.environ['TEST_CHEF'])
        sys.exit(0)
    if not state.exists(): sys.exit(int(os.environ.get('MISSING_HC_EXIT', '3')))
    print(state.read_text())
elif sys.argv[1] == 'kill':
    if os.environ.get('PAUSE_CLOSE'):
        import time
        pause = Path(os.environ['PAUSE_CLOSE'])
        pause.touch()
        for _ in range(200):
            if not pause.exists(): break
            time.sleep(.02)
    data = json.loads(state.read_text()); data['state'] = 'finished'; state.write_text(json.dumps(data))
elif sys.argv[1] == 'rm':
    if os.environ.get('FAIL_RM'): sys.exit(1)
    if os.environ.get('PAUSE_RM') and sys.argv[2] == 't-old':
        import time
        pause = Path(os.environ['PAUSE_RM'])
        pause.touch()
        for _ in range(200):
            if not pause.exists(): break
            time.sleep(.02)
    state.unlink()
''')
        hc.chmod(0o755)
        self.log = self.root / 'log'
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'], LTC_DB=str(self.db), HC_SESSION='wrong', HC_SOCKET='/wrong', STATE=str(self.state), LOG=str(self.log))

    def call(self, *args, now=None, tool='ltc-cook-control', interrupt_after=None):
        if now is None and interrupt_after is None:
            cmd = [ROOT / 'bin' / tool, *args]
        else:
            path = ROOT / 'bin' / ('ltc_cook_control.py' if tool == 'ltc-cook-control' else tool)
            script = """
import os
from pathlib import Path
import runpy
import socket
import sys
import time

path, now, interrupt_after = sys.argv[1:4]
sys.argv[:] = [path, *sys.argv[4:]]
sys.path.insert(0, str(Path(path).parent))
if now:
    time.time_ns = lambda: int(now)
    time.time = lambda: int(now) / 10**9

import ltc_cook_control as control
if interrupt_after == 'rm':
    action = control.hc_action
    def crash_after_rm(run, command, *args):
        action(run, command, *args)
        if command == 'rm':
            os._exit(87)
    control.hc_action = crash_after_rm
elif interrupt_after == 'worktree remove':
    remove = control.remove_worktree
    def crash_after_remove(*args, **kwargs):
        remove(*args, **kwargs)
        os._exit(87)
    control.remove_worktree = crash_after_remove
elif interrupt_after == 'cache entry':
    unlink = os.unlink
    def crash_after_unlink(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path in ('a', 'b'):
            os._exit(87)
    os.unlink = crash_after_unlink

if path.endswith('/ltc_cook_control.py'):
    sys.exit(control.main())
runpy.run_path(path, run_name='__main__')
"""
            cmd = [sys.executable, '-c', script, path,
                   '' if now is None else str(now), interrupt_after or '', *args]
        return subprocess.run(cmd, env=self.env, text=True, capture_output=True, timeout=30)

    def done(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done'")

    def close(self):
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cleanup(self, *, now=None, args=(), ok=True):
        result = self.call('cleanup', '1', *args, now=self.created + WEEK_NS if now is None else now)
        self.assertEqual(result.returncode, 0 if ok else 1, result)
        return json.loads(result.stdout)

    def commands(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def git(self, *args, checkout=None):
        return subprocess.check_output(['git', '-C', checkout or self.project, *args], text=True).strip()

    def managed(self, *, delivered=False):
        delivery = 'test-managed-delivery'
        admin = git_dir(self.worktree)
        (admin / ORIGIN_MARKER).write_text(delivery)
        with sqlite3.connect(self.db) as conn:
            setup(conn)
            ensure_reports(conn)
            reserve(conn, 1, delivery, 'cook', project_identity(self.project), [], 1, None, None)
            now = time.time()
            update(conn, 1, git_ready_at=now, ack_at=None if delivered else now, delivery_at=now,
                   stage='delivered' if delivered else 'acknowledged', terminal_intent_at=now,
                   git_admin=json.dumps(directory_identity(admin)), git_tree=json.dumps(directory_identity(self.worktree)))
            conn.execute('UPDATE worktree_origins SET token=?', (delivery,))
            if not delivered:
                conn.execute("""INSERT INTO cook_reports(run_id,outcome,validation,review_url)
                                VALUES (1,'Reviewed','checks passed','')""")
        self.labels.update({'ltc.generation': '1', 'ltc.delivery': delivery})
        self.state.write_text(json.dumps({'address': 't1', 'state': 'live', 'status': {'state': 'idle'},
                                          'labels': self.labels}))

    def managed_after_refused_attempt(self, *, second=False, authorize=True):
        self.managed()
        old = self.root / 'old-state'
        old.write_text(json.dumps({'address': 't-old', 'state': 'finished', 'cwd': str(self.worktree),
                                   'labels': dict(self.labels)}))
        self.env['STATE_t-old'] = str(old)
        with sqlite3.connect(self.db) as conn:
            conn.execute('''INSERT INTO cook_start_attempts(run_id,generation,delivery,terminal,state)
                VALUES (1,1,?,'t-old','refused_unstarted')''', (self.labels['ltc.delivery'],))
            update(conn, 1, generation=2)
        self.labels['ltc.generation'] = '2'
        if second:
            second_path = self.root / 'second-old-state'
            second_path.write_text(json.dumps({'address': 't-old2', 'state': 'finished', 'cwd': str(self.worktree),
                                               'labels': dict(self.labels)}))
            self.env['STATE_t-old2'] = str(second_path)
            with sqlite3.connect(self.db) as conn:
                conn.execute('''INSERT INTO cook_start_attempts(run_id,generation,delivery,terminal,state)
                    VALUES (1,2,?,'t-old2','refused_unstarted')''', (self.labels['ltc.delivery'],))
                update(conn, 1, generation=3)
            self.labels['ltc.generation'] = '3'
        self.state.write_text(json.dumps({'address': 't1', 'state': 'live', 'status': {'state': 'idle'},
                                          'labels': self.labels}))
        source = self.git('rev-parse', 'refs/heads/main')
        if authorize:
            self.authorize(self.git('rev-parse', 'refs/heads/main^{tree}'))
        self.done()
        return source, old

    def cancelled_start(self, *, state='live', sent=False, agent=None, recorded_failure=False):
        self.managed(delivered=True)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            if recorded_failure:
                conn.execute("UPDATE cook_runs SET launch_state='delivery_failed'")
            update(conn, 1, stage='terminal_created', terminal_at=time.time(), delivery_at=None,
                   problem='brief_delivery_failed' if recorded_failure else 'brief_delivery_unknown')
        terminal = {'address': 't1', 'state': state, 'cwd': str(self.worktree), 'labels': self.labels}
        if sent is not None:
            terminal['first_message'] = {'sent': sent}
        if agent is not None:
            terminal['status'] = {'state': agent}
        self.state.write_text(json.dumps(terminal))

    def authorize(self, tree, target='refs/heads/main', *, ok=True):
        return self.managed_command('authorize', '--report-id=1', '--approval=fixture-message-9',
                                    '--source-tree=' + tree, '--target=' + target,
                                    '--target-before=' + self.git('rev-parse', target), ok=ok)

    def managed_command(self, name, *options, ok=True, interrupt_after=None):
        result = self.call(name, *options, '--', '1', interrupt_after=interrupt_after)
        self.assertEqual(result.returncode, 0 if ok else 1, result)
        return json.loads(result.stdout)

    def prepare_integration(self, target='refs/heads/release', *, land=True):
        self.managed()
        if target != 'refs/heads/main':
            self.git('branch', target.removeprefix('refs/heads/'))
        (self.worktree / 'file').write_text('accepted')
        self.git('add', 'file', checkout=self.worktree)
        tree = self.git('write-tree', checkout=self.worktree)
        authorized = self.authorize(tree, target)
        self.assertEqual(authorized['state'], 'authorized')
        self.git('commit', '-qm', 'accepted', checkout=self.worktree)
        source = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        if land:
            self.git('switch', target.removeprefix('refs/heads/'))
            self.git('merge', '--ff-only', source)
        self.done()
        return source, target

    def finalize(self, source, target_after=None, **kwargs):
        return self.managed_command('finalize', *self.finalize_args(source, target_after), **kwargs)

    def finalize_args(self, source, target_after=None):
        return ('--source-commit=' + source, '--target-after=' + (target_after or source))

    def test_send_checks_identity_and_session(self):
        result = self.call('send', '1', 'Follow up')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.commands()
        self.assertEqual([c['args'][0] for c in calls], ['get', 'send'])
        self.assertTrue(all(c['session'] == 'my-session' and c['socket'] is None for c in calls))
        self.assertEqual(calls[1]['args'][1:], ['t1', 'Follow up'])

    def test_mismatch_refuses_and_close_requires_done(self):
        bad = dict(self.labels, **{'ltc.task': '2'})
        self.state.write_text(json.dumps({'address': 't1', 'state': 'live', 'labels': bad}))
        self.assertNotEqual(self.call('send', '1', 'hello').returncode, 0)
        self.assertEqual([c['args'][0] for c in self.commands()], ['get'])
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        self.assertEqual(len(self.commands()), 1)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get'])

    def test_cancelled_close_retains_unintegrated_commit_and_local_files(self):
        self.cancelled_start()
        original_terminal = json.loads(self.state.read_text())
        (self.worktree / 'file').write_text('unintegrated')
        self.git('commit', '-qam', 'unintegrated', checkout=self.worktree)
        original_head = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        (self.worktree / 'file').write_text('uncommitted')
        (self.worktree / 'local').write_text('untracked')
        with (self.project / '.git' / 'info' / 'exclude').open('a') as exclude:
            exclude.write('\nignored\n')
        (self.worktree / 'ignored').write_text('ignored data')

        self.assertEqual(self.close()['state'], 'closed')
        self.assertEqual(self.close()['state'], 'already_closed')
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get', 'kill', 'get', 'rm', 'get'])
        self.assertEqual(self.cleanup(ok=False)['state'], 'refused')
        self.assertEqual(self.git('rev-parse', 'HEAD', checkout=self.worktree), original_head)
        self.assertEqual((self.worktree / 'file').read_text(), 'uncommitted')
        self.assertEqual((self.worktree / 'local').read_text(), 'untracked')
        self.assertEqual((self.worktree / 'ignored').read_text(), 'ignored data')
        with sqlite3.connect(self.db) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(conn.execute('SELECT status FROM tasks').fetchone()[0], 'cancelled')
            self.assertEqual(tuple(conn.execute('SELECT terminal_only,last_run_id FROM closed_runs').fetchone()),
                             (1, None))
            run = dict(conn.execute('SELECT * FROM cook_runs WHERE id=1').fetchone())
            with self.assertRaisesRegex(Conflict, 'launch_terminal_closed'):
                terminal_receipt(conn, run, lookup(conn, 1), original_terminal, self.labels['ltc.registry'], ack=True)
            self.assertIsNone(lookup(conn, 1)['ack_at'])

    def test_cancelled_finished_close_recovers_after_removal(self):
        self.cancelled_start(state='finished', sent=None, recorded_failure=True)
        result = self.call('close', '1', interrupt_after='rm')
        self.assertEqual(result.returncode, 87, result)
        self.assertTrue(self.close()['reconciled'])
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get', 'rm', 'get'])
        self.assertTrue(self.worktree.exists())
        status = self.call('app', tool='ltc-status')
        self.assertEqual(json.loads(status.stdout)['runs'], [])
        history = self.call('--all', 'app', tool='ltc-status')
        self.assertEqual(json.loads(history.stdout)['runs'][0]['terminal_status']['state'], 'closed')

    def test_cancelled_acknowledged_cook_can_close_only_when_finished(self):
        self.managed()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            update(conn, 1, terminal_at=time.time())
        (self.worktree / 'local').write_text('retain this work')
        terminal = json.loads(self.state.read_text())
        terminal['cwd'] = str(self.worktree)
        self.state.write_text(json.dumps(terminal))

        live = self.call('close', '1')
        self.assertEqual(live.returncode, 1, live)
        self.assertIn('must be finished', json.loads(live.stdout)['reason'])
        self.assertTrue(self.state.exists())
        terminal.update(state='finished', cwd=str(self.worktree))
        self.state.write_text(json.dumps(terminal))

        interrupted = self.call('close', '1', interrupt_after='rm')
        self.assertEqual(interrupted.returncode, 87, interrupted)
        self.assertTrue(self.close()['reconciled'])
        self.assertEqual((self.worktree / 'local').read_text(), 'retain this work')
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT status FROM tasks').fetchone()[0], 'cancelled')
            self.assertEqual(conn.execute('SELECT outcome FROM cook_reports WHERE id=1').fetchone()[0], 'Reviewed')
            self.assertEqual(conn.execute('SELECT terminal_only FROM closed_runs').fetchone()[0], 1)

    def test_cancelled_acknowledged_close_refuses_replaced_terminal(self):
        self.managed()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            update(conn, 1, terminal_at=time.time())
        terminal = json.loads(self.state.read_text())
        terminal.update(state='finished', cwd=str(self.worktree))
        terminal['labels']['ltc.generation'] = 'wrong'
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('identity_mismatch', json.loads(result.stdout)['reason'])
        self.assertTrue(self.state.exists())
        terminal['labels']['ltc.generation'] = '1'
        terminal['cwd'] = str(self.project)
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('worktree could not be verified', json.loads(result.stdout)['reason'])
        self.assertTrue(self.state.exists())

    def test_cancelled_acknowledged_close_waits_for_owned_review(self):
        self.managed()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            update(conn, 1, terminal_at=time.time())
            conn.commit()
            runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup'](conn)
            conn.execute("INSERT INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('owned',1,'fixture',1,'open')")
            conn.execute("INSERT INTO lavish_owners(review,session,terminal,space,run_id) VALUES ('owned','my-session','t1','sp1',1)")
            conn.execute("INSERT INTO lavish_listeners(review,generation,session,terminal,state) VALUES ('owned','fixture','my-session','receiver','listening')")
        terminal = json.loads(self.state.read_text())
        terminal.update(state='finished', cwd=str(self.worktree))
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('unfinished Lavish review', json.loads(result.stdout)['reason'])
        self.assertTrue(self.state.exists())

    def test_cancelled_acknowledged_close_refuses_blocked_launch(self):
        self.managed()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            update(conn, 1, terminal_at=time.time(), blocked=1)
        terminal = json.loads(self.state.read_text())
        terminal.update(state='finished', cwd=str(self.worktree))
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('blocked Cook launch', json.loads(result.stdout)['reason'])
        self.assertTrue(self.state.exists())

    def test_cancelled_close_retry_refuses_changed_launch_generation(self):
        self.cancelled_start(state='finished')
        self.env['FAIL_RM'] = '1'
        failed = self.call('close', '1')
        self.assertEqual(failed.returncode, 1, failed)
        self.assertIn('Herdr rm failed', json.loads(failed.stdout)['reason'])
        del self.env['FAIL_RM']
        terminal = json.loads(self.state.read_text())
        terminal['labels']['ltc.generation'] = '2'
        self.state.write_text(json.dumps(terminal))
        with sqlite3.connect(self.db) as conn:
            # Simulate an older or externally modified registry that bypassed
            # the guard; the durable identity must still reject the retry.
            conn.execute('DROP TRIGGER ltc_operation_guard_cook_launches_update')
            update(conn, 1, generation=2)
        retry = self.call('close', '1')
        self.assertEqual(retry.returncode, 1, retry)
        self.assertIn('Close eligibility changed', json.loads(retry.stdout)['reason'])
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get', 'rm'])
        self.assertTrue(self.state.exists())

    def test_cancelled_close_preserves_unconfirmed_or_active_terminal(self):
        self.cancelled_start(sent=None)
        for sent, agent in ((None, None), (True, None), (False, 'working'), (False, 'idle')):
            with self.subTest(sent=sent, agent=agent):
                terminal = json.loads(self.state.read_text())
                terminal['first_message'] = {'sent': sent} if sent is not None else None
                terminal['status'] = {'state': agent} if agent else None
                self.state.write_text(json.dumps(terminal))
                result = self.call('close', '1')
                self.assertEqual(result.returncode, 1, result)
                self.assertIn('requires explicit failed delivery', json.loads(result.stdout)['reason'])
        self.assertTrue(self.state.exists())
        self.assertEqual([c['args'][0] for c in self.commands()], ['get'] * 4)

    def test_cancelled_close_preserves_wrong_identity_and_unrecorded_terminal(self):
        self.cancelled_start()
        terminal = json.loads(self.state.read_text())
        terminal['labels']['ltc.generation'] = '2'
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('identity_mismatch', json.loads(result.stdout)['reason'])
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_runs SET terminal=NULL')
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('requires a recorded terminal', json.loads(result.stdout)['reason'])
        self.assertEqual([c['args'][0] for c in self.commands()], ['get'])

    def test_cancelled_close_preserves_terminal_with_registry_evidence_of_work(self):
        self.cancelled_start()
        for key in ('harness_at', 'delivery_at', 'ack_at'):
            with self.subTest(receipt=key):
                with sqlite3.connect(self.db) as conn:
                    update(conn, 1, **{key: time.time()})
                result = self.call('close', '1')
                self.assertEqual(result.returncode, 1, result)
                self.assertIn('requires a recorded terminal', json.loads(result.stdout)['reason'])
                with sqlite3.connect(self.db) as conn:
                    update(conn, 1, **{key: None})
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO cook_reports(run_id,outcome,validation,review_url) VALUES (1,'Work','Pending','')")
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('saved work report', json.loads(result.stdout)['reason'])
        self.assertEqual(self.commands(), [])
        self.assertTrue(self.state.exists())

    def test_close_rechecks_after_kill(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get', 'kill', 'get', 'rm', 'get'])
        self.assertTrue(self.worktree.exists())
        status = subprocess.run([str(ROOT / 'bin/ltc-status'), 'app'], env=self.env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(status.stdout)['omitted']['runs'], 1)
        self.assertEqual(json.loads(status.stdout)['runs'], [])
        full = subprocess.run([str(ROOT / 'bin/ltc-status'), '--all', 'app'], env=self.env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(full.stdout)['runs'][0]['terminal_status'], {'state':'closed', 'reason':'verified_close'})
        self.assertEqual([c['args'][0] for c in self.commands()], ['get', 'get', 'kill', 'get', 'rm', 'get'])

    def close_during_terminal_observation(self, mutation):
        pause = self.root / 'pause-first-get'
        command = [ROOT / 'bin/ltc-cook-control', 'close', '1']
        with subprocess.Popen(command, env=self.env | {'PAUSE_GET': str(pause)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    mutation(writer)
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=20)
        return process.returncode, json.loads(output), error

    def test_close_preflight_does_not_hold_registry_writer_during_herdr(self):
        self.done()
        code, result, error = self.close_during_terminal_observation(
            lambda conn: conn.execute("INSERT INTO tasks(project_id,title) VALUES (1,'unrelated task')"))
        self.assertEqual(code, 0, error or result)
        self.assertEqual(result['state'], 'closed')

    def test_close_preflight_rejects_task_reopened_during_herdr(self):
        self.done()
        code, result, _ = self.close_during_terminal_observation(
            lambda conn: conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1"))
        self.assertEqual(code, 1)
        self.assertIn('Task is not marked done', result['reason'])
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_close_preflight_rejects_launch_changed_during_herdr(self):
        self.managed()
        self.done()
        code, result, _ = self.close_during_terminal_observation(
            lambda conn: conn.execute('UPDATE cook_launches SET generation=2 WHERE run_id=1'))
        self.assertEqual(code, 1)
        self.assertIn('identity or close eligibility changed', result['reason'])
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_close_preflight_detects_review_started_during_herdr(self):
        self.done()
        with sqlite3.connect(self.db) as conn:
            runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup'](conn)
        def open_review(conn):
            conn.execute("INSERT INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('owned',1,'fixture',1,'open')")
            conn.execute("INSERT INTO lavish_owners(review,session,terminal,space,run_id) VALUES ('owned','my-session','t1','sp1',1)")
            conn.execute("INSERT INTO lavish_listeners(review,generation,session,terminal,state) VALUES ('owned','fixture','my-session','receiver','listening')")
        code, result, _ = self.close_during_terminal_observation(open_review)
        self.assertEqual(code, 1)
        self.assertIn('unfinished Lavish review', result['reason'])
        self.assertTrue(self.state.exists())

    def test_cancelled_close_preflight_detects_report_saved_during_herdr(self):
        self.cancelled_start()
        def save_report(conn):
            conn.execute("INSERT INTO cook_reports(run_id,outcome,validation,review_url) VALUES (1,'Work','Pending','')")
        code, result, _ = self.close_during_terminal_observation(save_report)
        self.assertEqual(code, 1)
        self.assertIn('saved work report', result['reason'])
        self.assertTrue(self.state.exists())

    def cleanup_during_terminal_observation(self, mutation, *, plan=False, pause_git=False):
        self.done()
        terminal = json.loads(self.state.read_text())
        terminal['state'] = 'finished'
        self.state.write_text(json.dumps(terminal))
        pause = self.root / 'pause-cleanup-get'
        now = self.created + WEEK_NS + 60 * 10**9
        script = '''import json, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
now = int(sys.argv[2]); time.time_ns = lambda: now; time.time = lambda: now / 10**9
import ltc_cook_control
if sys.argv[3] == 'plan':
    with ltc_cook_control.open_registry(Path(os.environ['LTC_DB']), write=False) as conn:
        print(json.dumps(ltc_cook_control.perform(conn, 1, 'cleanup', plan=True)))
    sys.exit(0)
sys.argv = [sys.argv[1], 'cleanup', '1']
sys.exit(ltc_cook_control.main())
'''
        command = [sys.executable, '-c', script, str(ROOT / 'bin/ltc_cook_control.py'), str(now),
                   'plan' if plan else 'remove']
        env = dict(self.env)
        if pause_git:
            real_git = shutil.which('git')
            self.assertIsNotNone(real_git)
            git = self.root / 'git'
            git.write_text('''#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
pause = Path(os.environ['PAUSE_GIT']); marker = pause.with_suffix('.seen')
if not marker.exists():
    marker.touch(); pause.touch()
    for _ in range(200):
        if not pause.exists(): break
        time.sleep(.02)
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
            git.chmod(0o755)
            env.update(PAUSE_GIT=str(pause), REAL_GIT=real_git)
        else:
            env['PAUSE_GET'] = str(pause)
        with subprocess.Popen(command, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    mutation(writer)
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=30)
        return process.returncode, json.loads(output), error

    def test_cleanup_preflight_does_not_hold_registry_writer_during_herdr(self):
        code, result, error = self.cleanup_during_terminal_observation(
            lambda conn: conn.execute("INSERT INTO tasks(project_id,title) VALUES (1,'unrelated task')"))
        self.assertEqual(code, 0, error or result)
        self.assertEqual(result['state'], 'removed')

    def test_cleanup_preflight_rejects_task_reopened_during_herdr(self):
        code, result, _ = self.cleanup_during_terminal_observation(
            lambda conn: conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1"))
        self.assertEqual(code, 1)
        self.assertIn('cleanup eligibility changed', result['reason'])
        self.assertTrue(self.worktree.exists())

    def test_cleanup_preflight_rejects_new_run_during_herdr(self):
        def add_run(conn):
            conn.execute('''INSERT INTO cook_runs(task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                SELECT task_id,project_id,space,worktree,base,'t2',hc_session,'new',profile,'started'
                FROM cook_runs WHERE id=1''')
        code, result, _ = self.cleanup_during_terminal_observation(add_run)
        self.assertEqual(code, 1)
        self.assertIn('registry state changed', result['reason'])
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='cleanup_intents'").fetchone():
                self.assertEqual(conn.execute('SELECT count(*) FROM cleanup_intents').fetchone()[0], 0)

    def test_cleanup_plan_does_not_hold_registry_reader_during_herdr(self):
        code, result, error = self.cleanup_during_terminal_observation(
            lambda conn: conn.execute("INSERT INTO tasks(project_id,title) VALUES (1,'unrelated task')"), plan=True)
        self.assertEqual(code, 0, error or result)
        self.assertEqual(result['state'], 'eligible')
        self.assertTrue(self.worktree.exists())

    def test_cleanup_plan_rejects_task_changed_during_herdr(self):
        code, result, error = self.cleanup_during_terminal_observation(
            lambda conn: conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1"), plan=True)
        self.assertEqual(code, 0, error)
        self.assertEqual(result['state'], 'refused')
        self.assertIn('registry state changed', result['reason'])
        self.assertTrue(self.worktree.exists())

    def test_cleanup_preflight_does_not_hold_registry_writer_during_git(self):
        code, result, error = self.cleanup_during_terminal_observation(
            lambda conn: conn.execute("INSERT INTO tasks(project_id,title) VALUES (1,'unrelated task')"), pause_git=True)
        self.assertEqual(code, 0, error or result)
        self.assertEqual(result['state'], 'removed')

    def test_close_waits_for_owned_lavish_review_and_final_feedback(self):
        self.done()
        (self.project / '.git' / 'info' / 'exclude').write_text('ignored-file\n')
        local_files = {'file': 'tracked edit', 'new-file': 'untracked', 'ignored-file': 'ignored'}
        for path, contents in local_files.items():
            (self.worktree / path).write_text(contents)
        setup = runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup']
        with sqlite3.connect(self.db) as conn:
            setup(conn)
            conn.executemany("""INSERT INTO lavish_reviews(id,project_id,source,port,phase)
                VALUES (?,1,'fixture',1,'open')""", [('owned',), ('chef',)])
            conn.executemany("""INSERT INTO lavish_owners(review,session,terminal,space,run_id)
                VALUES (?,'my-session',?,'sp1',?)""", [('owned', 't1', 1), ('chef', 'chef', None)])
            conn.executemany("""INSERT INTO lavish_listeners(review,generation,session,terminal,state)
                VALUES (?,'fixture','my-session',?,'listening')""", [('owned', 'receiver'), ('chef', 'other-receiver')])
        refusal = self.call('close', '1')
        self.assertEqual(refusal.returncode, 1)
        self.assertIn('unfinished Lavish review', refusal.stdout)
        self.assertTrue(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE lavish_reviews SET phase='ended' WHERE id='owned'")
        refusal = self.call('close', '1')
        self.assertEqual(refusal.returncode, 1)
        self.assertIn('unfinished Lavish review', refusal.stdout)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE lavish_listeners SET state='finished' WHERE review='owned'")
            conn.execute("INSERT INTO lavish_batches(id,review,payload) VALUES (1,'owned','{}')")
        refusal = self.call('close', '1')
        self.assertEqual(refusal.returncode, 1)
        self.assertIn('unacknowledged Lavish feedback', refusal.stdout)
        self.assertTrue(all(c['args'][0] == 'get' for c in self.commands()))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE lavish_batches SET ack_at=CURRENT_TIMESTAMP")
        self.assertEqual(self.close()['state'], 'closed')
        for path, contents in local_files.items():
            self.assertEqual((self.worktree / path).read_text(), contents)
        self.assertTrue(all(c['args'][1] == 't1' for c in self.commands()))


    def test_reused_path_excludes_closed_lifecycle(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done'")
            conn.execute("CREATE TABLE closed_runs (run_id INTEGER PRIMARY KEY, last_run_id INTEGER)")
            conn.execute("INSERT INTO closed_runs VALUES (1,NULL)")
            conn.execute("""INSERT INTO cook_runs (task_id,project_id,space,worktree,base,terminal,
                hc_session,name,profile,launch_state) SELECT task_id,project_id,space,worktree,base,
                't2',hc_session,name,profile,launch_state FROM cook_runs WHERE id=1""")
        self.state.write_text(json.dumps({'address': 't2', 'state': 'finished',
                                         'labels': dict(self.labels, **{'ltc.run': '2'})}))
        self.assertEqual(self.close()['state'], 'already_closed')
        self.assertTrue(self.worktree.is_dir())
        result = self.call('close', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.worktree.exists())
        self.assertTrue(all(c['args'][1] == 't2' for c in self.commands()))
        result = self.call('cleanup', '2', now=self.created + 2 * WEEK_NS)
        self.assertIn('creation time or identity is unverified', json.loads(result.stdout)['reason'])
        self.assertTrue(self.worktree.exists())

    def test_pending_legacy_close_only_removes_the_verified_terminal(self):
        self.done()
        data = json.loads(self.state.read_text())
        data['state'] = 'finished'
        self.state.write_text(json.dumps(data))
        with sqlite3.connect(self.db) as conn:
            base = conn.execute('SELECT base FROM cook_runs WHERE id=1').fetchone()[0]
            identity = json.dumps([1, 1, 1, 'sp1', self.labels['ltc.registry'], 'my-session',
                                   't1', base, None, str(self.project)])
            conn.execute('''CREATE TABLE pending_closes (worktree TEXT PRIMARY KEY, run_id INTEGER,
                identity TEXT, last_run_id INTEGER, discarded INTEGER)''')
            conn.execute('INSERT INTO pending_closes VALUES (?,1,?,1,0)', (str(self.worktree), identity))
        self.assertIn('legacy terminal close', self.cleanup(ok=False)['reason'])
        self.assertEqual(self.close()['state'], 'closed')
        self.assertEqual(self.cleanup()['state'], 'already_removed')
        self.assertTrue(self.worktree.exists())

    def test_landed_change_can_be_closed(self):
        (self.worktree / 'file').write_text('landed')
        subprocess.run(['git', '-C', str(self.worktree), 'add', 'file'], check=True)
        subprocess.run(['git', '-C', str(self.worktree), 'commit', '-qm', 'work'], check=True)
        head = subprocess.run(['git', '-C', str(self.worktree), 'rev-parse', 'HEAD'], text=True, capture_output=True, check=True).stdout.strip()
        subprocess.run(['git', '-C', str(self.project), 'merge', '--ff-only', head], capture_output=True, check=True)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        self.assertTrue(json.loads(self.call('check', '1').stdout)['safe_to_remove'])
        self.close()
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.cleanup(now=self.created + WEEK_NS + 10**9)['state'], 'removed')
        self.assertFalse(self.worktree.exists())
        self.assertEqual((self.project / 'file').read_text(), 'landed')

    def test_failed_terminal_removal_is_not_recorded_as_closed(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='closed_runs'").fetchone()
            if exists:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM closed_runs').fetchone()[0], 0)
        self.assertTrue(self.state.exists())
        self.state.unlink()
        status = subprocess.run([str(ROOT / 'bin/ltc-status'), 'app'], env=self.env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(status.stdout)['runs'][0]['terminal_status']['state'], 'unknown')

    def test_pending_close_fences_only_affected_task_and_can_be_cancelled(self):
        self.done()
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO tasks(project_id,title) VALUES (1,'unrelated')")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
            conn.execute("UPDATE tasks SET status='in_progress' WHERE id=2")
        del self.env['FAIL_RM']
        result = self.call('cancel-intent', '--operation=close', '1')
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)['state'], 'intent_cancelled')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_registry_cli_can_update_other_tasks_but_not_fenced_task(self):
        self.done()
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        blocked = self.call('task', 'update', '1', '--status', 'in_progress', tool='ltc-db')
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('operation pending', blocked.stderr)
        other = self.call('task', 'add', 'app', 'independent', tool='ltc-db')
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertEqual(self.call('cancel-intent', '--operation=close', '1').returncode, 0)
        changed = self.call('task', 'update', '1', '--status', 'in_progress', tool='ltc-db')
        self.assertEqual(changed.returncode, 0, changed.stderr)

    def test_cannot_cancel_close_intent_if_terminal_is_missing(self):
        self.done()
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        self.state.unlink()
        result = self.call('cancel-intent', '--operation=close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('could not be verified', json.loads(result.stdout)['reason'])
        with sqlite3.connect(self.db) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")

    def test_pending_close_fences_identity_launch_and_new_review(self):
        self.managed()
        self.done()
        with sqlite3.connect(self.db) as conn:
            runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup'](conn)
            conn.execute("INSERT INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('candidate',1,'fixture',1,'preparing')")
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            for sql in ("UPDATE projects SET space='new' WHERE id=1",
                        "UPDATE cook_runs SET terminal='other' WHERE id=1",
                        'UPDATE cook_launches SET generation=2 WHERE run_id=1',
                        "UPDATE worktree_origins SET token='changed' WHERE run_id=1",
                        "INSERT INTO managed_caches(run_id,identity) VALUES (1,'{}')",
                        "INSERT INTO cook_finalizations(run_id,report_id,approval,identity,source_head,source_tree,target,target_before) VALUES (1,1,'a','{}','a','b','c','d')",
                        "INSERT INTO lavish_owners(review,session,terminal,space,run_id) VALUES ('candidate','my-session','t1','sp1',1)"):
                with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                    conn.execute(sql)
            token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
            conn.execute("INSERT OR IGNORE INTO registry_identity(id,token) VALUES (1,'new')")
            conn.execute("INSERT OR REPLACE INTO registry_identity(id,token) VALUES (1,'new')")
            self.assertEqual(conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0], token)
            conn.execute("UPDATE projects SET description='unrelated' WHERE id=1")
        del self.env['FAIL_RM']
        self.assertEqual(self.close()['state'], 'closed')

    def test_pending_intent_fences_optional_tables_created_afterward(self):
        self.done()
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            # A process from the previous version may not install guards in
            # its own setup. The close must have created them already.
            self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='ltc_operation_guard_cook_launches_insert'").fetchone())
            self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='ltc_operation_guard_lavish_owner_insert'").fetchone())
            setup(conn)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                reserve(conn, 1, 'new-delivery', 'cook', {}, [], 1, None, None)
        with sqlite3.connect(self.db) as conn:
            runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup'](conn)
            conn.execute("INSERT INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('candidate',1,'fixture',1,'preparing')")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                conn.execute("INSERT INTO lavish_owners(review,session,terminal,space,run_id) VALUES ('candidate','my-session','t1','sp1',1)")
        del self.env['FAIL_RM']
        self.assertEqual(self.close()['state'], 'closed')

    def test_pending_close_fences_review_reopening_and_feedback_replacement(self):
        self.done()
        with sqlite3.connect(self.db) as conn:
            runpy.run_path(str(ROOT / 'bin/ltc-lavish'))['setup'](conn)
            conn.execute("INSERT INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('owned',1,'fixture',1,'ended')")
            conn.execute("INSERT INTO lavish_owners(review,session,terminal,space,run_id) VALUES ('owned','my-session','t1','sp1',1)")
            conn.execute("INSERT INTO lavish_listeners(review,generation,session,terminal,state) VALUES ('owned','fixture','my-session','receiver','finished')")
            conn.execute("INSERT INTO lavish_batches(id,review,payload,ack_at) VALUES (42,'owned','{}',CURRENT_TIMESTAMP)")
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            for sql in ("UPDATE lavish_reviews SET phase='open' WHERE id='owned'",
                        "UPDATE lavish_reviews SET project_id=2 WHERE id='owned'",
                        "UPDATE lavish_reviews SET member_id=2 WHERE id='owned'",
                        "INSERT OR REPLACE INTO lavish_reviews(id,project_id,source,port,phase) VALUES ('owned',1,'fixture',1,'open')",
                        "UPDATE lavish_batches SET ack_at=NULL WHERE id=42",
                        "DELETE FROM lavish_batches WHERE id=42",
                        "UPDATE lavish_listeners SET state='listening' WHERE review='owned'"):
                with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                    conn.execute(sql)
        del self.env['FAIL_RM']
        self.assertEqual(self.close()['state'], 'closed')

    def test_close_effect_allows_unrelated_writes_and_fences_its_task(self):
        self.done()
        pause = self.root / 'pause-close-effect'
        command = [ROOT / 'bin/ltc-cook-control', 'close', '1']
        with subprocess.Popen(command, env=self.env | {'PAUSE_CLOSE': str(pause)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    writer.execute("INSERT INTO tasks(project_id,title) VALUES (1,'independent')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE tasks SET id=99 WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE projects SET space='other' WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE projects SET id=99 WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("INSERT INTO project_members(project_id,name,path,common_dir) VALUES (1,'late','/late','/late/.git')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE cook_runs SET terminal='other' WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("INSERT INTO cook_reports(run_id,outcome,validation,review_url) VALUES (1,'late','check','')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("INSERT OR REPLACE INTO tasks(id,project_id,title,status) VALUES (1,1,'replaced','todo')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("INSERT OR REPLACE INTO projects(id,name,path,space) VALUES (1,'replaced','/other','other')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("""INSERT OR REPLACE INTO cook_runs(id,task_id,project_id,space,worktree,base,hc_session,name,profile,launch_state)
                            VALUES (1,2,1,'sp1','/other','other','other','other','default','started')""")
                report_env = self.env | {'HC_TERMINAL_ID': 't1', 'HC_SESSION': 'my-session'}
                report_env.pop('HC_SOCKET', None)
                report = subprocess.run([ROOT / 'bin/ltc-report', '--outcome', 'late', '--validation', 'checks'],
                                        env=report_env, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(report.returncode, 0, report.stdout)
                self.assertIn('closure state changed', report.stderr)
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, error or output)
        self.assertEqual(json.loads(output)['state'], 'closed')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
        self.assertTrue(self.worktree.exists())

    def test_unrelated_close_can_finish_while_first_close_waits_in_herdr(self):
        self.done()
        second_tree = self.root / 'second-tree'
        second_tree.mkdir()
        second_state = self.root / 'second-state'
        labels = self.labels | {'ltc.run': '2', 'ltc.task': '2'}
        second_state.write_text(json.dumps({'address': 't2', 'state': 'finished', 'labels': labels}))
        self.env['STATE_t2'] = str(second_state)
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO tasks(project_id,title,status) VALUES (1,'second','done')")
            conn.execute('''INSERT INTO cook_runs(task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                SELECT 2,project_id,space,?,base,'t2',hc_session,'second',profile,'started' FROM cook_runs WHERE id=1''',
                         (str(second_tree),))
        pause = self.root / 'pause-first-close'
        command = [ROOT / 'bin/ltc-cook-control', 'close', '1']
        with subprocess.Popen(command, env=self.env | {'PAUSE_CLOSE': str(pause)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                second = self.call('close', '2')
                self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
                self.assertEqual(json.loads(second.stdout)['state'], 'closed')
                self.assertFalse(second_state.exists())
                self.assertTrue(self.state.exists())
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, error or output)
        self.assertEqual(json.loads(output)['state'], 'closed')

    def test_pending_cleanup_can_be_cancelled_only_with_intact_worktree(self):
        self.done()
        terminal = json.loads(self.state.read_text())
        terminal['state'] = 'finished'
        self.state.write_text(json.dumps(terminal))
        real_git = shutil.which('git')
        git = self.root / 'git'
        git.write_text('''#!/usr/bin/env python3
import os, sys
if 'worktree' in sys.argv and 'remove' in sys.argv: sys.exit(71)
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
        git.chmod(0o755)
        self.env['REAL_GIT'] = real_git
        result = self.cleanup(now=self.created + WEEK_NS + 60 * 10**9, ok=False)
        self.assertEqual(result['state'], 'refused')
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
        cancelled = self.call('cancel-intent', '--operation=cleanup', '1')
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr or cancelled.stdout)
        self.assertEqual(json.loads(cancelled.stdout)['state'], 'intent_cancelled')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
        self.assertTrue(self.worktree.exists())

    def test_cannot_cancel_cleanup_intent_after_worktree_removed(self):
        self.done()
        terminal = json.loads(self.state.read_text())
        terminal['state'] = 'finished'
        self.state.write_text(json.dumps(terminal))
        interrupted = self.call('cleanup', '1', now=self.created + WEEK_NS + 60 * 10**9,
                                interrupt_after='worktree remove')
        self.assertEqual(interrupted.returncode, 87, interrupted)
        self.assertFalse(self.worktree.exists())
        refused = self.call('cancel-intent', '--operation=cleanup', '1')
        self.assertEqual(refused.returncode, 1, refused)
        self.assertIn('already removed', json.loads(refused.stdout)['reason'])
        self.assertEqual(self.cleanup(now=self.created + WEEK_NS + 60 * 10**9)['state'], 'removed')

    def test_cleanup_effect_allows_unrelated_writes_and_fences_its_task(self):
        self.done()
        terminal = json.loads(self.state.read_text())
        terminal['state'] = 'finished'
        self.state.write_text(json.dumps(terminal))
        real_git = shutil.which('git')
        git = self.root / 'git'
        git.write_text('''#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
if 'worktree' in sys.argv and 'remove' in sys.argv:
    pause = Path(os.environ['PAUSE_REMOVE']); pause.touch()
    for _ in range(200):
        if not pause.exists(): break
        time.sleep(.02)
os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *sys.argv[1:]])
''')
        git.chmod(0o755)
        pause = self.root / 'pause-remove'
        now = self.created + WEEK_NS + 60 * 10**9
        script = '''import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
now = int(sys.argv[2]); time.time_ns = lambda: now; time.time = lambda: now / 10**9
import ltc_cook_control
sys.argv = [sys.argv[1], 'cleanup', '1']
sys.exit(ltc_cook_control.main())
'''
        command = [sys.executable, '-c', script, str(ROOT / 'bin/ltc_cook_control.py'), str(now)]
        env = self.env | {'REAL_GIT': real_git, 'PAUSE_REMOVE': str(pause)}
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    writer.execute("INSERT INTO tasks(project_id,title) VALUES (1,'independent')")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE tasks SET status='in_progress' WHERE id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE worktree_origins SET token='changed' WHERE run_id=1")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'operation pending'):
                        writer.execute("UPDATE projects SET space='other' WHERE id=1")
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, error or output)
        self.assertEqual(json.loads(output)['state'], 'removed')
        self.assertFalse(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='in_progress' WHERE id=1")

    def test_terminal_removal_retry_preserves_the_worktree(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done'")
        self.env['FAIL_RM'] = '1'
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        self.assertTrue(self.worktree.exists())
        (self.worktree / 'new').write_text('preserve')
        del self.env['FAIL_RM']
        original = self.state.read_text()
        self.state.write_text(json.dumps({'address': 't1', 'state': 'finished', 'labels': {}}))
        self.assertNotEqual(self.call('close', '1').returncode, 0)
        self.state.write_text(original)
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.worktree / 'new').read_text(), 'preserve')
        self.assertFalse(self.state.exists())

    def test_uncommitted_changes_require_explicit_discard(self):
        (self.worktree / 'file').write_text('unfinished change')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        report = self.call('check', '1')
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertTrue(json.loads(report.stdout)['dirty'])
        self.close()
        self.assertIn('tracked, untracked or ignored changes', self.cleanup(ok=False)['reason'])
        self.assertEqual((self.worktree / 'file').read_text(), 'unfinished change')
        self.assertIn('filesystem activity', self.cleanup(args=('--discard-changes',), ok=False)['reason'])
        self.assertTrue(self.cleanup(now=self.created + WEEK_NS + 60 * 10**9,
                                     args=('--discard-changes',))['discarded_changes'])
        self.assertFalse(self.worktree.exists())

    def test_unlanded_commit_and_revert_are_not_safe(self):
        (self.worktree / 'file').write_text('work')
        subprocess.run(['git', '-C', str(self.worktree), 'add', 'file'], check=True)
        subprocess.run(['git', '-C', str(self.worktree), 'commit', '-qm', 'work'], check=True)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        first = json.loads(self.call('check', '1').stdout)
        self.assertFalse(first['commit_on_main'])
        self.close()
        self.assertIn('HEAD is not an ancestor', self.cleanup(ok=False)['reason'])
        head = subprocess.run(['git', '-C', str(self.worktree), 'rev-parse', 'HEAD'], text=True, capture_output=True, check=True).stdout.strip()
        subprocess.run(['git', '-C', str(self.project), 'merge', '--ff-only', head], capture_output=True, check=True)
        subprocess.run(['git', '-C', str(self.project), 'revert', '--no-edit', head], capture_output=True, check=True)
        report = json.loads(self.call('check', '1').stdout)
        self.assertTrue(report['commit_on_main'])
        self.assertFalse(report['changed_paths_match_main'])
        self.assertIn('changed paths differ', self.cleanup(ok=False)['reason'])
        self.assertTrue(self.worktree.exists())

    def test_ignored_files_are_preserved_without_discard(self):
        (self.project / '.git' / 'info' / 'exclude').write_text('ignored-file\n')
        (self.worktree / 'ignored-file').write_text('private')
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=1")
        self.close()
        self.assertIn('ignored changes', self.cleanup(ok=False)['reason'])
        self.assertTrue((self.worktree / 'ignored-file').exists())

    def test_age_boundary_and_unknown_creation(self):
        self.done()
        self.close()
        self.assertIn('younger than 7 days', self.cleanup(now=self.created + WEEK_NS - 1, ok=False)['reason'])
        with sqlite3.connect(self.db) as conn:
            conn.execute('DELETE FROM worktree_origins')
        self.assertIn('unverified', self.cleanup(now=self.created + 2 * WEEK_NS, ok=False)['reason'])
        self.assertTrue(self.worktree.is_dir())

    def test_manual_cleanup_refuses_pending_preview(self):
        settings = self.root / 'preview.json'
        settings.write_text(json.dumps({'argv': ['app', '{port}'], 'port': 23452,
                                        'tailnet': 'example.invalid', 'https_port': 23453}))
        queued = self.call('preview', '1', '1', '1', '--profile', str(settings), tool='ltc-services')
        self.assertEqual(queued.returncode, 0, queued.stderr)
        self.done()
        refused = self.cleanup(ok=False)
        self.assertIn('preview withdrawal is pending', refused['reason'])
        self.assertTrue(self.worktree.is_dir())

    def test_exactly_seven_days_and_repeated_cleanup(self):
        self.done()
        self.close()
        self.assertEqual(self.cleanup()['state'], 'removed')
        self.worktree.mkdir()
        self.assertEqual(self.cleanup()['state'], 'already_removed')
        self.assertTrue(self.worktree.exists())

    def test_changed_git_receipt_preserves_worktree(self):
        self.done()
        self.close()
        (git_dir(self.worktree) / 'ltc-worktree-origin').write_text('different checkout')
        self.assertIn('unverified', self.cleanup(now=self.created + 2 * WEEK_NS, ok=False)['reason'])

    def test_legacy_worktree_without_marker_refuses_old_age_and_explicit_discard(self):
        self.done()
        self.close()
        marker = git_dir(self.worktree) / 'ltc-worktree-origin'
        marker.unlink()
        now = self.created + 2 * WEEK_NS
        plan = self.call('plan', now=now, tool='ltc-cleanup')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        result = json.loads(plan.stdout)['results'][0]
        self.assertEqual(result['state'], 'refused')
        self.assertIn('creation time or identity is unverified', result['reason'])
        refused = self.cleanup(now=now, args=('--discard-changes',), ok=False)
        self.assertIn('creation time or identity is unverified', refused['reason'])
        self.assertTrue((self.worktree / 'file').is_file())
        self.assertFalse(marker.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM cleanup_intents WHERE operation='cleanup'").fetchone())

    def test_recent_directory_activity_preserves_clean_worktree(self):
        self.done()
        self.close()
        scratch = self.worktree / 'temporary'
        scratch.write_text('later removed')
        scratch.unlink()
        self.assertIn('filesystem activity', self.cleanup(ok=False)['reason'])

    def test_active_or_unknown_terminal_is_never_killed(self):
        self.done()
        for state in ('working', 'blocked', None):
            with self.subTest(state=state):
                data = json.loads(self.state.read_text())
                data['status'] = {'state': state}
                self.state.write_text(json.dumps(data))
                self.assertEqual(self.call('close', '1').returncode, 1)
                self.assertIn('live Cook', self.cleanup(ok=False)['reason'])
        self.assertTrue(all(c['args'][0] == 'get' for c in self.commands()))

    def test_batch_plan_throttle_reports_and_retry(self):
        self.done()
        now = self.created + WEEK_NS
        plan = self.call('plan', now=now, tool='ltc-cleanup')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn('live Cook', json.loads(plan.stdout)['results'][0]['reason'])
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='cook_reports'").fetchone())
        first = self.call('run', now=now, tool='ltc-cleanup')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)['results'][0]['state'], 'refused')
        with sqlite3.connect(self.db) as conn:
            report = conn.execute('SELECT outcome, validation FROM cook_reports').fetchone()
            self.assertIn('weekly cleanup batch 1', report[0])
            self.assertIn('live Cook', report[1])
        self.close()
        repeat = self.call('run', now=now + 10**9, tool='ltc-cleanup')
        self.assertEqual(json.loads(repeat.stdout)['state'], 'not_due')
        second = self.call('run', now=now + WEEK_NS, tool='ltc-cleanup')
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)['results'][0]['state'], 'removed')

    def test_schedule_detects_installed_missing_and_duplicate(self):
        entry = self.call('schedule', tool='ltc-cleanup')
        self.assertEqual(entry.returncode, 0, entry.stderr)
        cron = self.root / 'crontab'
        contents = self.root / 'crontab-fixture'
        cron.write_text('#!/bin/sh\ncat "$CRONTAB_FIXTURE"\n')
        cron.chmod(0o755)
        self.env['CRONTAB_FIXTURE'] = str(contents)
        for text, expected in (('', 'not_installed'), (entry.stdout, 'installed'),
                               (entry.stdout * 2, 'modified_or_duplicate')):
            contents.write_text(text)
            status = self.call('status', tool='ltc-cleanup')
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(json.loads(status.stdout)['schedule']['state'], expected)
        contents.write_text(entry.stdout)
        cron_command = entry.stdout.split(maxsplit=5)[5]
        subprocess.run(['/bin/sh', '-c', cron_command], env=self.env, check=True, capture_output=True)
        status = json.loads(self.call('status', tool='ltc-cleanup').stdout)
        self.assertEqual(status['schedule']['execution'], 'recent')
        self.assertEqual(status['last_batch']['state'], 'completed')
        cron.write_text('#!/bin/sh\necho "crontab: no crontab for fixture" >&2\nexit 1\n')
        status = json.loads(self.call('status', tool='ltc-cleanup').stdout)
        self.assertEqual(status['schedule']['state'], 'not_installed')

    def test_interrupted_batch_resumes_pending_items(self):
        self.done()
        self.close()
        now = self.created + WEEK_NS
        initial = self.call('run', now=now - WEEK_NS, tool='ltc-cleanup')
        self.assertEqual(initial.returncode, 0, initial.stderr)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cleanup_batches SET state='running',finished_at=NULL")
            conn.execute('UPDATE cleanup_items SET result=NULL')
        status = self.call('status', tool='ltc-cleanup')
        self.assertEqual(json.loads(status.stdout)['last_batch']['state'], 'interrupted')
        result = self.call('run', now=now, tool='ltc-cleanup')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['batch_id'], 1)
        self.assertEqual(json.loads(result.stdout)['results'][0]['state'], 'removed')

    def test_terminal_only_close_recovers_after_interruption_immediately_after_rm(self):
        self.done()
        result = self.call('close', '1', interrupt_after='rm')
        self.assertEqual(result.returncode, 87, result.stderr)
        self.assertFalse(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT operation,run_id FROM cleanup_intents').fetchall(), [('close', 1)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM closed_runs').fetchone()[0], 0)
        self.env['MISSING_HC_EXIT'] = '7'
        self.assertEqual(self.call('close', '1').returncode, 1)
        del self.env['MISSING_HC_EXIT']
        self.assertTrue(self.close()['reconciled'])
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(sum(c['args'][0] == 'rm' for c in self.commands()), 1)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT terminal_only,last_run_id FROM closed_runs').fetchall(), [(1, None)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cleanup_intents').fetchone()[0], 0)

    def test_terminal_only_close_recovers_from_receipt_write_failure(self):
        self.done()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE closed_runs (run_id INTEGER PRIMARY KEY, last_run_id INTEGER, terminal_only INTEGER)')
            conn.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON closed_runs
                BEGIN SELECT RAISE(ABORT, 'close receipt write failed'); END""")
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('close receipt write failed', json.loads(result.stdout)['reason'])
        self.assertFalse(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('DROP TRIGGER fail_receipt')
        self.state.write_text(json.dumps({'address': 't1', 'state': 'finished', 'labels': {}}))
        refused = self.call('close', '1')
        self.assertIn('identity_mismatch', json.loads(refused.stdout)['reason'])
        self.assertTrue(self.state.exists())
        self.state.unlink()
        self.assertTrue(self.close()['reconciled'])
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(sum(c['args'][0] == 'rm' for c in self.commands()), 1)

    def test_finished_terminal_can_close_after_independent_worktree_removal(self):
        self.done()
        terminal = json.loads(self.state.read_text())
        terminal['state'] = 'finished'
        self.state.write_text(json.dumps(terminal))
        self.assertEqual(self.cleanup()['state'], 'removed')
        self.assertTrue(self.state.exists())
        self.assertEqual(self.close()['state'], 'closed')
        self.assertFalse(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT terminal_only FROM closed_runs').fetchall(), [(1,)])
            self.assertEqual(conn.execute('SELECT run_id FROM removed_worktrees').fetchall(), [(1,)])

    def test_batch_recovers_after_interruption_immediately_after_git_remove(self):
        self.done()
        self.close()
        now = self.created + WEEK_NS
        result = self.call('run', now=now, tool='ltc-cleanup', interrupt_after='worktree remove')
        self.assertEqual(result.returncode, 87, result.stderr)
        self.assertFalse(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT operation,run_id FROM cleanup_intents').fetchall(), [('cleanup', 1)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM removed_worktrees').fetchone()[0], 0)
        status = json.loads(self.call('status', tool='ltc-cleanup').stdout)
        self.assertEqual(status['last_batch']['state'], 'interrupted')
        self.worktree.mkdir()
        replacement = self.worktree / 'replacement'
        replacement.write_text('preserve')
        self.assertIn('path was reused', self.cleanup(ok=False)['reason'])
        self.assertEqual(replacement.read_text(), 'preserve')
        replacement.unlink()
        self.worktree.rmdir()
        plan = self.call('plan', now=now, tool='ltc-cleanup')
        self.assertEqual(json.loads(plan.stdout)['results'][0]['state'], 'pending_confirmation')
        retry = self.call('run', now=now, tool='ltc-cleanup')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        batch = json.loads(retry.stdout)
        self.assertEqual(batch['batch_id'], 1)
        self.assertTrue(batch['results'][0]['reconciled'])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT run_id FROM removed_worktrees').fetchall(), [(1,)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cleanup_intents').fetchone()[0], 0)

    def test_batch_receipt_write_failure_keeps_item_pending_for_same_batch(self):
        self.done()
        self.close()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS removed_worktrees (run_id INTEGER PRIMARY KEY, worktree TEXT)')
            conn.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON removed_worktrees
                BEGIN SELECT RAISE(ABORT, 'cleanup receipt write failed'); END""")
        now = self.created + WEEK_NS
        result = self.call('run', now=now, tool='ltc-cleanup')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('cleanup receipt write failed', result.stderr)
        self.assertFalse(self.worktree.exists())
        status = json.loads(self.call('status', tool='ltc-cleanup').stdout)
        self.assertEqual(status['last_batch']['state'], 'failed')
        self.assertEqual(status['last_batch']['results'], [{'run_id': 1, 'state': 'pending'}])
        with sqlite3.connect(self.db) as conn:
            self.assertIn('cleanup receipt write failed', conn.execute('SELECT validation FROM cook_reports').fetchone()[0])
            conn.execute('DROP TRIGGER fail_receipt')
        retry = self.call('run', now=now, tool='ltc-cleanup')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        batch = json.loads(retry.stdout)
        self.assertEqual(batch['batch_id'], 1)
        self.assertTrue(batch['results'][0]['reconciled'])

    def test_existing_head_requires_acceptance_and_finalizes_without_structured_report_tree(self):
        self.managed()
        target = 'refs/heads/main'
        check = self.managed_command('check', '--target=' + target)
        head = check['worktree_commit']
        tree = check['worktree_head_tree']
        self.assertEqual(tree, self.git('rev-parse', 'HEAD^{tree}', checkout=self.worktree))
        self.assertEqual(check['target_commit'], head)
        refusal = self.finalize(head, ok=False)
        self.assertIn('cook_authorize', refusal['reason'])
        self.assertTrue(self.worktree.exists())
        self.assertEqual([c['args'][0] for c in self.commands()], ['get'])

        self.assertEqual(self.authorize(tree)['state'], 'authorized')
        self.done()
        self.assertEqual(self.finalize(head)['state'], 'completed')
        self.assertEqual(self.git('rev-parse', target), head)

    def test_confirmed_release_closes_cook_and_removes_only_managed_resources(self):
        source, target = self.prepare_integration()
        self.assertNotEqual(self.git('rev-parse', 'refs/heads/main'), source)
        check = self.call('check', '--target=' + target, '--', '1')
        self.assertEqual(check.returncode, 0, check)
        self.assertTrue(json.loads(check.stdout)['safe_to_remove'])
        cache = Path(self.managed_command('cache-create')['cache'])
        populated = self.call('cache-use', '--approval=fixture-deps', '1', '--', sys.executable, '-c',
                              "import os; from pathlib import Path; "
                              "(Path(os.environ['LTC_MANAGED_CACHE']) / 'packages').write_text('reproducible')")
        self.assertEqual(populated.returncode, 0, populated)
        self.managed_command('cache-seal', '--recipe=fixture packages from locked versions')
        self.assertIn('Use finalize', self.cleanup(ok=False)['reason'])
        admin = git_dir(self.worktree)
        result = self.finalize(source)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['target'], target)
        self.assertTrue(all(result[key] for key in ('integrated_at', 'terminal_closed_at',
                                                     'worktree_removed_at', 'cache_removed_at')))
        self.assertFalse(self.state.exists())
        self.assertFalse(self.worktree.exists())
        self.assertFalse(admin.exists())
        self.assertFalse(cache.exists())
        self.assertEqual(self.git('rev-parse', target), source)
        self.assertEqual(self.finalize(source), result)
        self.assertEqual(self.managed_command('finalization-status'), result)
        self.assertEqual([c['args'][0] for c in self.commands() if c['args'][0] != 'get'], ['kill', 'rm'])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT validation FROM cook_reports WHERE id=1').fetchall(),
                             [('checks passed',)])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_finalization_closes_refused_earlier_generation(self):
        source, old = self.managed_after_refused_attempt()
        self.assertEqual(self.finalize(source)['state'], 'completed')
        self.assertFalse(old.exists())
        self.assertFalse(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT run_id,generation,closed_at IS NOT NULL FROM refused_terminal_closures').fetchall(),
                             [(1, 1, 1)])
        self.assertEqual(self.finalize(source)['state'], 'completed')

    def test_finalization_reconciles_interrupted_refused_terminal_close(self):
        source, old = self.managed_after_refused_attempt()
        interrupted = self.call('finalize', *self.finalize_args(source), '--', '1', interrupt_after='rm')
        self.assertEqual(interrupted.returncode, 87, interrupted)
        self.assertFalse(old.exists())
        self.assertTrue(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT closed_at FROM refused_terminal_closures').fetchone(), (None,))
        self.assertEqual(self.finalize(source)['state'], 'completed')
        self.assertFalse(self.state.exists())

    def test_refused_terminal_removal_does_not_hold_registry_writer(self):
        source, old = self.managed_after_refused_attempt()
        pause = self.root / 'pause-old-rm'
        command = [ROOT / 'bin/ltc-cook-control', 'finalize', *self.finalize_args(source), '--', '1']
        with subprocess.Popen(command, env=self.env | {'PAUSE_RM': str(pause)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                for _ in range(200):
                    if pause.exists() or process.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    writer.execute('BEGIN IMMEDIATE')
                    writer.execute("UPDATE projects SET description='unrelated update' WHERE id=1")
            finally:
                pause.unlink(missing_ok=True)
                output, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, error or output)
        self.assertFalse(old.exists())

    def test_finalization_preserves_mismatched_refused_terminal(self):
        source, old = self.managed_after_refused_attempt()
        terminal = json.loads(old.read_text())
        terminal['labels']['ltc.generation'] = 'wrong'
        old.write_text(json.dumps(terminal))
        result = self.finalize(source, ok=False)
        self.assertIn('identity_mismatch', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_finalization_leaves_refused_attempt_when_current_cook_is_active(self):
        source, old = self.managed_after_refused_attempt()
        terminal = json.loads(self.state.read_text())
        terminal['status']['state'] = 'working'
        self.state.write_text(json.dumps(terminal))
        result = self.finalize(source, ok=False)
        self.assertIn('not verified idle or done', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())
        self.assertIsNone(result['terminal_intent_at'])

    def test_finalization_checks_all_refused_terminals_before_removing_any(self):
        source, old = self.managed_after_refused_attempt(second=True)
        second = Path(self.env['STATE_t-old2'])
        terminal = json.loads(second.read_text())
        terminal['labels']['ltc.generation'] = 'wrong'
        second.write_text(json.dumps(terminal))
        result = self.finalize(source, ok=False)
        self.assertIn('identity_mismatch', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(second.exists())
        terminal['labels']['ltc.generation'] = '2'
        second.write_text(json.dumps(terminal))
        self.assertEqual(self.finalize(source)['state'], 'completed')
        self.assertFalse(old.exists())
        self.assertFalse(second.exists())

    def test_finalization_preserves_worktree_if_refused_terminal_is_missing_before_intent(self):
        source, old = self.managed_after_refused_attempt()
        terminal = old.read_text()
        old.unlink()
        result = self.finalize(source, ok=False)
        self.assertIn('missing before a closure intent', result['reason'])
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM refused_terminal_closures').fetchone(), (0,))
        old.write_text(terminal)
        self.assertEqual(self.finalize(source)['state'], 'completed')

    def test_completed_old_finalization_can_reconcile_refused_terminal(self):
        source, old = self.managed_after_refused_attempt()
        terminal = old.read_text()
        completed = self.finalize(source)
        # Simulate a finalization made before per-generation receipts existed.
        with sqlite3.connect(self.db) as conn:
            conn.execute('DELETE FROM refused_terminal_closures')
        old.write_text(terminal)
        self.assertEqual(self.finalize(source), completed)
        self.assertFalse(old.exists())

    def test_closed_refused_terminal_reappearing_is_not_removed(self):
        source, old = self.managed_after_refused_attempt()
        terminal = old.read_text()
        self.assertEqual(self.finalize(source)['state'], 'completed')
        old.write_text(terminal)
        refused = self.finalize(source, ok=False)
        self.assertIn('Previously closed terminal attempt still exists', refused['reason'])
        self.assertTrue(old.exists())

    def test_completed_finalization_will_not_close_attempt_after_task_reopened(self):
        source, old = self.managed_after_refused_attempt()
        terminal = old.read_text()
        self.finalize(source)
        with sqlite3.connect(self.db) as conn:
            conn.execute('DELETE FROM refused_terminal_closures')
            conn.execute("UPDATE tasks SET status='in_progress'")
        old.write_text(terminal)
        result = self.finalize(source, ok=False)
        self.assertIn('Finalization owner identity changed', result['reason'])
        self.assertTrue(old.exists())

    def test_refused_terminal_receipt_write_failure_can_retry(self):
        source, old = self.managed_after_refused_attempt()
        # Initialize the finalization tables before installing the fault.
        with sqlite3.connect(self.db) as conn:
            conn.execute('''CREATE TRIGGER fail_refused_receipt BEFORE UPDATE OF closed_at ON refused_terminal_closures
                BEGIN SELECT RAISE(ABORT, 'refused receipt failed'); END''')
        refused = self.finalize(source, ok=False)
        self.assertIn('refused receipt failed', refused['reason'])
        self.assertFalse(old.exists())
        self.assertTrue(self.state.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('DROP TRIGGER fail_refused_receipt')
        self.assertEqual(self.finalize(source)['state'], 'completed')

    def test_refused_terminal_is_not_removed_if_intent_write_fails(self):
        source, old = self.managed_after_refused_attempt()
        with sqlite3.connect(self.db) as conn:
            conn.execute('''CREATE TRIGGER fail_refused_intent BEFORE INSERT ON refused_terminal_closures
                BEGIN SELECT RAISE(ABORT, 'refused intent failed'); END''')
        result = self.finalize(source, ok=False)
        self.assertIn('refused intent failed', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('DROP TRIGGER fail_refused_intent')
        self.assertEqual(self.finalize(source)['state'], 'completed')

    def test_refused_terminal_retry_rejects_changed_attempt_identity(self):
        source, old = self.managed_after_refused_attempt()
        self.env['FAIL_RM'] = '1'
        self.assertIn('Herdr rm failed', self.finalize(source, ok=False)['reason'])
        del self.env['FAIL_RM']
        terminal = json.loads(old.read_text())
        terminal['labels']['ltc.delivery'] = 'replacement'
        old.write_text(json.dumps(terminal))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_start_attempts SET delivery='replacement' WHERE run_id=1 AND generation=1")
        result = self.finalize(source, ok=False)
        self.assertIn('different identity', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())

    def test_refused_terminal_retry_rejects_deleted_attempt_evidence(self):
        source, old = self.managed_after_refused_attempt()
        self.env['FAIL_RM'] = '1'
        self.assertIn('Herdr rm failed', self.finalize(source, ok=False)['reason'])
        del self.env['FAIL_RM']
        with sqlite3.connect(self.db) as conn:
            conn.execute('DELETE FROM cook_start_attempts WHERE run_id=1 AND generation=1')
        result = self.finalize(source, ok=False)
        self.assertIn('attempt evidence is missing', result['reason'])
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())

    def test_legacy_close_reconciles_refused_attempt_and_preserves_worktree(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        self.assertEqual(self.close()['state'], 'closed')
        self.assertFalse(old.exists())
        self.assertFalse(self.state.exists())
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT closed_at IS NOT NULL FROM refused_terminal_closures').fetchone(), (1,))

    def test_legacy_close_recovers_after_refused_terminal_removal(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        interrupted = self.call('close', '1', interrupt_after='rm')
        self.assertEqual(interrupted.returncode, 87, interrupted)
        self.assertFalse(old.exists())
        self.assertTrue(self.state.exists())
        self.assertEqual(self.close()['state'], 'closed')
        self.assertFalse(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_repeated_legacy_close_reconciles_previously_leaked_attempt(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        self.state.unlink()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE closed_runs (run_id INTEGER PRIMARY KEY, last_run_id INTEGER, terminal_only INTEGER)')
            conn.execute('INSERT INTO closed_runs VALUES (1,NULL,1)')
        self.assertEqual(self.close()['state'], 'already_closed')
        self.assertFalse(old.exists())
        self.assertTrue(self.worktree.exists())

    def test_cancelled_close_reconciles_refused_attempt(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='cancelled'")
            update(conn, 1, terminal_at=time.time())
        terminal = json.loads(self.state.read_text())
        terminal.update(state='finished', cwd=str(self.worktree))
        self.state.write_text(json.dumps(terminal))
        self.assertEqual(self.close()['state'], 'closed')
        self.assertFalse(old.exists())
        self.assertTrue(self.worktree.exists())

    def test_legacy_close_preserves_mismatched_refused_attempt(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        terminal = json.loads(old.read_text())
        terminal['labels']['ltc.generation'] = 'wrong'
        old.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('identity_mismatch', result.stdout)
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())

    def test_legacy_close_does_not_remove_old_attempt_while_cook_is_active(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        terminal = json.loads(self.state.read_text())
        terminal['status']['state'] = 'working'
        self.state.write_text(json.dumps(terminal))
        result = self.call('close', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('not verified idle or done', result.stdout)
        self.assertTrue(old.exists())
        self.assertTrue(self.state.exists())

    def test_close_attempts_handles_retry_without_recorded_current_terminal(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET status='in_progress'")
            conn.execute("UPDATE cook_runs SET terminal=NULL,launch_state='starting'")
            update(conn, 1, stage='git_ready', terminal_at=None, terminal_intent_at=None,
                   harness_at=None, delivery_at=None, ack_at=None)
        result = self.call('close-attempts', '1')
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((json.loads(result.stdout)['state'], json.loads(result.stdout)['attempts']), ('reconciled', 1))
        self.assertFalse(old.exists())
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.call('close-attempts', '1').returncode, 0)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT status FROM tasks').fetchone(), ('in_progress',))
            self.assertIsNone(conn.execute('SELECT terminal FROM cook_runs').fetchone()[0])

    def test_close_attempts_rejects_mismatched_or_busy_terminal(self):
        _, old = self.managed_after_refused_attempt(authorize=False)
        terminal = json.loads(old.read_text())
        terminal['labels']['ltc.generation'] = 'wrong'
        old.write_text(json.dumps(terminal))
        result = self.call('close-attempts', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('identity_mismatch', result.stdout)
        self.assertTrue(old.exists())
        terminal['labels']['ltc.generation'] = '1'
        old.write_text(json.dumps(terminal))
        with task_lock(self.db.resolve(), 1):
            result = self.call('close-attempts', '1')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('Another operation is active', result.stdout)
        self.assertTrue(old.exists())

    def test_finalize_queues_configured_target_and_waits_for_preview_acknowledgment(self):
        with socket.socket() as branch, socket.socket() as preview, socket.socket() as remote:
            try:
                for reserved in (branch, preview, remote):
                    reserved.bind(('127.0.0.1', 0))
            except PermissionError as error:
                raise unittest.SkipTest('Tests require loopback socket permission') from error
            branch_port, preview_port, remote_port = (sock.getsockname()[1] for sock in (branch, preview, remote))
        argv = [sys.executable, '-m', 'http.server', '{port}', '--bind', '{host}']
        settings = self.root / 'branch.json'
        settings.write_text(json.dumps({'argv': argv, 'port': branch_port}))
        configured = self.call('configure-branch', '1', 'main', '--profile', str(settings), tool='ltc-services')
        self.assertEqual(configured.returncode, 0, configured.stderr)
        preview_profile = self.root / 'preview.json'
        preview_profile.write_text(json.dumps({'argv': argv, 'port': preview_port, 'tailnet': 'example.invalid',
                                               'https_port': remote_port}))
        requested = self.call('preview', '1', '1', '1', '--profile', str(preview_profile), tool='ltc-services')
        self.assertEqual(requested.returncode, 0, requested.stderr)
        source, _ = self.prepare_integration('refs/heads/main')
        pending = self.finalize(source, ok=False)
        self.assertTrue(pending['integrated_at'])
        self.assertIn('withdrawal is pending', pending['problem'])
        self.assertTrue(self.worktree.is_dir())
        self.assertTrue(self.state.exists())

        def service_status():
            status = self.call('status', tool='ltc-services')
            return json.loads(status.stdout)['services']

        branch, preview = service_status()
        self.assertEqual((branch['branch'], branch['target_revision']), ('main', source))
        self.assertEqual(preview['state'], 'stopping')
        manager = subprocess.Popen([ROOT / 'bin/ltc-services', 'run', '--tailscale', str(self.root / 'no-tailscale')],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def shutdown():
            if manager.poll() is None:
                manager.terminate()
            manager.wait(timeout=20)

        self.addCleanup(shutdown)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            branch, preview = service_status()
            if branch['state'] == 'ready' and preview['state'] == 'stopped':
                break
            time.sleep(0.1)
        self.assertEqual((branch['state'], preview['state']), ('ready', 'stopped'))
        self.assertEqual(branch['revision'], source)
        self.assertEqual(subprocess.check_output(['curl', '--noproxy', '*', '-fsS', '--max-time', '3',
                                                   branch['url'] + 'file']), b'accepted')
        complete = self.finalize(source)
        self.assertEqual(complete['state'], 'completed')
        self.assertFalse(self.worktree.exists())
        with sqlite3.connect(service_db(self.db)) as store:
            self.assertEqual(store.execute("SELECT generation FROM services WHERE key='branch:1:0:main'").fetchone(),
                             (1,))

    def test_target_move_and_cherry_pick_preserve_cook(self):
        source, target = self.prepare_integration(land=False)
        self.git('switch', target.removeprefix('refs/heads/'))
        self.git('cherry-pick', source)
        # Git may produce the identical commit when both parent and metadata
        # happen to match. Rewrite the message without changing the tree.
        self.git('commit', '--amend', '-qm', 'different revision')
        after = self.git('rev-parse', target)
        self.assertIn('no longer descends', self.finalize(source, ok=False)['reason'])
        result = self.finalize(source, after, ok=False)
        self.assertIn('exact Cook commit', result['reason'])
        self.assertIsNone(result['integrated_at'])
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_fresh_approval_supersedes_a_changed_source_and_retains_history(self):
        self.managed()
        base = self.git('rev-parse', 'main')
        tree = self.git('rev-parse', 'HEAD^{tree}', checkout=self.worktree)
        self.authorize(tree)
        with sqlite3.connect(self.db) as conn:
            conn.execute("""INSERT INTO cook_reports(run_id,outcome,validation,review_url)
                            VALUES (1,'Revised result','checks passed','')""")
        (self.worktree / 'file').write_text('revision')
        self.git('add', 'file', checkout=self.worktree)
        revised = self.git('write-tree', checkout=self.worktree)
        args = ('--report-id=2', '--approval=second-review', '--source-tree=' + revised,
                '--target=refs/heads/main', '--target-before=' + base)
        self.assertIn('must supersede', self.managed_command('authorize', *args, ok=False)['reason'])
        self.assertEqual(self.managed_command('authorize', *args, '--supersedes=1')['report_id'], 2)
        self.git('commit', '-qm', 'revised', checkout=self.worktree)
        source = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        self.git('merge', '--ff-only', source)
        self.done()
        self.assertEqual(self.finalize(source)['source_tree'], revised)
        with sqlite3.connect(self.db) as conn:
            prior = conn.execute('SELECT evidence FROM finalization_acceptance_history WHERE report_id=1').fetchone()
            self.assertEqual(json.loads(prior[0])['source_tree'], tree)

    def test_retry_uses_recorded_integration_after_a_later_edit(self):
        source, target = self.prepare_integration()
        self.env['FAIL_RM'] = '1'
        self.assertIn('Herdr rm failed', self.finalize(source, ok=False)['reason'])
        del self.env['FAIL_RM']
        (self.project / 'file').write_text('later work')
        self.git('commit', '-qam', 'edit the same path later')
        tip = self.git('rev-parse', target)
        done = self.finalize(source)
        self.assertEqual(done['removal_target_tip'], tip)
        self.assertEqual(done['target_after'], source)
        self.assertEqual((self.project / 'file').read_text(), 'later work')

    def test_integration_must_contain_reviewed_content_even_when_source_is_an_ancestor(self):
        source, _ = self.prepare_integration(target='refs/heads/main', land=False)
        self.git('merge', '--no-ff', '-s', 'ours', '-m', 'merge omitting approved content', source)
        after = self.git('rev-parse', 'HEAD')
        self.assertIn('first-parent history', self.finalize(source, ok=False)['reason'])
        result = self.finalize(source, after, ok=False)
        self.assertIn('approved content', result['reason'])
        self.assertIsNone(result['integrated_at'])
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())

    def test_amended_merge_requires_exact_retention_before_cleanup(self):
        self.managed()
        base = self.git('rev-parse', 'main')
        self.git('branch', 'topic')
        self.git('switch', 'topic')
        (self.project / 'file').write_text('initial result')
        self.git('commit', '-qam', 'topic change')
        self.git('switch', 'main')
        self.git('merge', '--no-ff', '-m', 'initial merge', 'topic', checkout=self.worktree)
        old = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        (self.worktree / 'file').write_text('corrected result')
        self.git('commit', '--amend', '-qam', 'corrected merge', checkout=self.worktree)
        source = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        self.assertNotEqual(self.git('rev-parse', old + '^{tree}'), self.git('rev-parse', source + '^{tree}'))
        self.authorize(self.git('rev-parse', source + '^{tree}'))
        self.git('merge', '--ff-only', source)
        (self.project / 'file').write_text('later integration')
        self.git('commit', '-qam', 'edit the same path after integration')
        tip = self.git('rev-parse', 'main')
        self.done()

        archive = RETAINED_AMENDMENTS + old
        blocked = self.finalize(source, ok=False)
        self.assertIn(archive, blocked['reason'])
        self.assertEqual(blocked['target_after'], source)
        self.assertIsNone(blocked['terminal_intent_at'])
        self.git('update-ref', archive, base)
        self.assertIn('exact retained ref', self.finalize(source, ok=False)['reason'])
        self.git('update-ref', archive, old, base)

        crashed = self.call('finalize', *self.finalize_args(source), '--', '1',
                            interrupt_after='worktree remove')
        self.assertEqual(crashed.returncode, 87, crashed)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.finalize(source)['removal_target_tip'], tip)
        self.assertEqual(self.git('rev-parse', archive), old)
        self.assertEqual(self.git('show', archive + ':file'), 'initial result')
        self.assertEqual(self.git('show', source + ':file'), 'corrected result')
        self.assertEqual((self.project / 'file').read_text(), 'later integration')

    def test_unowned_entries_and_unlanded_reflog_block_managed_cleanup(self):
        source, _ = self.prepare_integration()
        ignored = self.worktree / 'ignored'
        (self.project / '.git' / 'info' / 'exclude').write_text('ignored\n')
        ignored.write_text('user data')
        result = self.finalize(source, ok=False)
        self.assertIn('ignored changes', result['reason'])
        self.assertTrue(result['integrated_at'])
        self.assertEqual(ignored.read_text(), 'user data')
        ignored.unlink()
        empty = self.worktree / 'empty'
        empty.mkdir()
        self.assertIn('unexpected entry', self.finalize(source, ok=False)['reason'])
        empty.rmdir()
        self.git('commit', '--allow-empty', '-qm', 'local only', checkout=self.worktree)
        local = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        self.git('update-ref', RETAINED_AMENDMENTS + local, local)
        self.git('switch', '--detach', source, checkout=self.worktree)
        (git_dir(self.worktree) / 'COMMIT_EDITMSG').write_text('accepted\n')
        self.assertIn('outside the approved target', self.finalize(source, ok=False)['reason'])
        self.assertTrue(self.state.exists())

    def test_ignored_database_requires_separate_preservation_from_sealed_cache(self):
        source, _ = self.prepare_integration()
        (self.project / '.git' / 'info' / 'exclude').write_text('local.sqlite3\n')
        database = self.worktree / 'local.sqlite3'
        conn = sqlite3.connect(database)
        with conn:
            conn.execute("CREATE TABLE records AS SELECT 'valuable data' AS contents")
        conn.close()
        cache = Path(self.managed_command('cache-create')['cache'])
        (cache / 'generated').write_text('reproducible')
        self.managed_command('cache-seal', '--recipe=rebuild from pinned inputs')

        result = self.finalize(source, ok=False)
        self.assertIn('ignored changes', result['reason'])
        self.assertIsNone(result['terminal_intent_at'])
        self.assertTrue(database.exists())
        self.assertTrue(cache.exists())
        preserved = database.rename(self.root / database.name)
        self.assertEqual(self.finalize(source)['state'], 'completed')
        self.assertFalse(cache.exists())
        conn = sqlite3.connect(preserved)
        self.assertEqual(conn.execute('SELECT contents FROM records').fetchall(), [('valuable data',)])
        conn.close()

    def test_incomplete_reflog_blocks_managed_cleanup(self):
        source, _ = self.prepare_integration()
        with (git_dir(self.worktree) / 'logs' / 'HEAD').open('ab') as log:
            log.write(b'partial entry')
        self.assertIn('Incomplete Cook HEAD reflog', self.finalize(source, ok=False)['reason'])
        self.assertTrue(self.worktree.exists())
        self.assertTrue(self.state.exists())

    def test_cache_links_and_foreign_files_are_preserved(self):
        source, _ = self.prepare_integration()
        cache = Path(self.managed_command('cache-create')['cache'])
        outside = self.root / 'outside'
        outside.write_text('keep')
        parent = cache.parent
        moved = parent.with_name('moved-cache')
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        self.assertIn('path is redirected', self.managed_command(
            'cache-seal', '--recipe=rebuild', ok=False)['reason'])
        parent.unlink()
        moved.rename(parent)
        link = cache / 'linked'
        link.symlink_to(outside)
        self.assertIn('link or special file', self.managed_command(
            'cache-seal', '--recipe=rebuild', ok=False)['reason'])
        link.unlink()
        os.link(outside, link)
        self.assertIn('link or special file', self.managed_command(
            'cache-seal', '--recipe=rebuild', ok=False)['reason'])
        link.unlink()
        self.managed_command('cache-seal', '--recipe=rebuild')
        link.write_text('foreign')
        self.assertIn('sealed inventory', self.finalize(source, ok=False)['reason'])
        self.assertEqual(link.read_text(), 'foreign')
        self.assertEqual(outside.read_text(), 'keep')
        self.assertTrue(self.state.exists())

    def test_herdr_failure_and_partial_worktree_removal_retain_intents(self):
        source, _ = self.prepare_integration()
        self.env['FAIL_RM'] = '1'
        failure = self.finalize(source, ok=False)
        self.assertIn('Herdr rm failed', failure['reason'])
        self.assertTrue(failure['terminal_intent_at'])
        self.assertIsNone(failure['terminal_closed_at'])
        self.assertTrue(self.worktree.exists())
        del self.env['FAIL_RM']
        crashed = self.call('finalize', *self.finalize_args(source), '--', '1', interrupt_after='rm')
        self.assertEqual(crashed.returncode, 87, crashed)
        self.assertFalse(self.state.exists())
        admin = git_dir(self.worktree)
        hold = admin.with_name('held-admin')
        admin.rename(hold)
        self.assertIn('partial', self.finalize(source, ok=False)['reason'])
        self.assertTrue(self.worktree.exists())
        hold.rename(admin)
        crashed = self.call('finalize', *self.finalize_args(source), '--', '1', interrupt_after='worktree remove')
        self.assertEqual(crashed.returncode, 87, crashed)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.finalize(source)['state'], 'completed')
        self.assertEqual(sum(c['args'][0] == 'kill' for c in self.commands()), 1)

    def test_cache_interruption_only_accepts_a_subset_of_the_seal_after_intent(self):
        source, _ = self.prepare_integration()
        cache = Path(self.managed_command('cache-create')['cache'])
        (cache / 'a').write_text('one')
        (cache / 'b').write_text('two')
        self.managed_command('cache-seal', '--recipe=fixture')
        # Inject a failure at the cache receipt boundary and simulate the
        # subset left by an interrupted filesystem traversal.
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TRIGGER fail_cache_receipt BEFORE UPDATE OF cache_removed_at ON cook_finalizations
                BEGIN SELECT RAISE(ABORT, 'test cache receipt failure'); END""")
        crashed = self.call('finalize', *self.finalize_args(source), '--', '1', interrupt_after='cache entry')
        self.assertEqual(crashed.returncode, 87, crashed)
        self.assertTrue(cache.exists())
        self.assertEqual(len(list(cache.iterdir())), 1)
        unexpected = cache / 'user-file'
        unexpected.write_text('keep')
        self.assertIn('sealed inventory', self.finalize(source, ok=False)['reason'])
        self.assertEqual(unexpected.read_text(), 'keep')
        unexpected.unlink()
        self.assertIn('test cache receipt failure', self.finalize(source, ok=False)['reason'])
        self.assertFalse(cache.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('DROP TRIGGER fail_cache_receipt')
        self.assertEqual(self.finalize(source)['state'], 'completed')

    def test_finalization_does_not_hold_the_registry_writer_during_herdr(self):
        source, _ = self.prepare_integration()
        second = (self.root / 'second').resolve()
        self.git('worktree', 'add', '--detach', str(second), 'main')
        base = self.git('rev-parse', 'refs/heads/main')
        second_state = self.root / 'second-terminal'
        second_delivery = 'second-test-delivery'
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO tasks (project_id,title,status) VALUES (1,'Second','done')")
            conn.execute("""INSERT INTO cook_runs
                (task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                VALUES (2,1,'sp1',?,?,'t2','my-session','second','default','started')""", (str(second), base))
            record_creation(conn, 2, second, operation=second_delivery)
            reserve(conn, 2, second_delivery, 'second', project_identity(self.project), [], 1, None, None)
            now = time.time()
            update(conn, 2, git_ready_at=now, ack_at=now, stage='acknowledged', terminal_intent_at=now,
                   git_admin=json.dumps(directory_identity(git_dir(second))),
                   git_tree=json.dumps(directory_identity(second)))
            conn.execute("""INSERT INTO cook_reports(run_id,outcome,validation,review_url)
                            VALUES (2,'Reviewed second','checks','')""")
        labels = self.labels | {'ltc.run': '2', 'ltc.task': '2', 'ltc.delivery': second_delivery}
        second_state.write_text(json.dumps({'address': 't2', 'state': 'finished', 'labels': labels}))
        self.env['STATE_t2'] = str(second_state)
        authorized = self.call('authorize', '--report-id=2', '--approval=fixture-second',
                               '--source-tree=' + self.git('rev-parse', 'main^{tree}'), '--target=refs/heads/main',
                               '--target-before=' + base, '--', '2')
        self.assertEqual(authorized.returncode, 0, authorized)
        pause = self.root / 'pause'
        command = [ROOT / 'bin' / 'ltc-cook-control', 'finalize', *self.finalize_args(source), '--', '1']
        with subprocess.Popen(command, env=self.env | {'PAUSE_CLOSE': str(pause)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as active:
            try:
                for _ in range(150):
                    if pause.exists():
                        break
                    time.sleep(.02)
                self.assertTrue(pause.exists())
                self.assertEqual(self.finalize(source, ok=False)['state'], 'busy')
                with sqlite3.connect(self.db, timeout=.2) as writer:
                    writer.execute('BEGIN IMMEDIATE')
                    with task_lock(self.db.resolve(), 2) as fd:
                        self.assertIsNotNone(fd)
                completed = self.call('finalize', *self.finalize_args(base), '--', '2')
                self.assertEqual(completed.returncode, 0, completed)
                self.assertFalse(second.exists())
                self.assertFalse(second_state.exists())
                self.assertTrue(self.worktree.exists())
            finally:
                pause.unlink(missing_ok=True)
                output, error = active.communicate(timeout=20)
            self.assertEqual(active.returncode, 0, error or output)

    def test_additive_migration_on_a_backup_preserves_existing_tables(self):
        self.managed()
        copy = self.root / 'backup.sqlite'
        with sqlite3.connect(self.db) as original, sqlite3.connect(copy) as backup:
            original.backup(backup)
            tables = ('projects', 'tasks', 'cook_runs', 'cook_launches', 'cook_reports', 'worktree_origins')
            expected = {table: backup.execute('SELECT * FROM ' + table).fetchall() for table in tables}
            self.env['LTC_DB'] = str(copy)
            status = self.managed_command('finalization-status')
            self.assertEqual(status['state'], 'not_authorized')
            self.assertIsNone(backup.execute("SELECT 1 FROM sqlite_master WHERE name='finalization_schema'").fetchone())
            tree = self.git('rev-parse', 'HEAD^{tree}', checkout=self.worktree)
            self.assertEqual(self.authorize(tree)['state'], 'authorized')
            self.assertEqual(backup.execute('SELECT version FROM finalization_schema').fetchall(), [(1,)])
            for table in tables:
                self.assertEqual(backup.execute('SELECT * FROM ' + table).fetchall(), expected[table])
            self.assertEqual(backup.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertIsNone(original.execute("SELECT 1 FROM sqlite_master WHERE name='finalization_schema'").fetchone())

    def test_chef_finalization_over_production_mcp(self):
        self.managed(delivered=True)
        env = self.env | {'HC_TERMINAL_ID': 'chef', 'HC_SESSION': 'my-session'}
        env.pop('HC_SOCKET')
        bind_chef(env, 'sp1')
        server = [sys.executable, '-I', '-B', ROOT / 'bin/ltc_chef_tools.py',
                  'codex', self.db, 'app', self.project]

        def rpc(method, **params):
            request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
            response = subprocess.run(server, input=json.dumps(request) + '\n', env=env,
                                      text=True, capture_output=True, check=True, timeout=20)
            return json.loads(response.stdout)['result']

        def invoke(name, *, error=False, structured=True, **arguments):
            result = rpc('tools/call', name=name, arguments=arguments)
            self.assertEqual(bool(result.get('isError')), error, result)
            output = result['content'][0]['text']
            return json.loads(output) if structured else output

        tools = {tool['name']: tool['inputSchema'] for tool in rpc('tools/list')['tools']}
        expected = {
            'cook_authorize': {'run_id', 'report_id', 'approval', 'source_tree', 'target', 'target_before'},
            'cook_finalize': {'run_id', 'source_commit', 'target_after'},
            'cook_finalization_status': {'run_id'},
        }
        for name, required in expected.items():
            self.assertEqual(set(tools[name]['required']), required)
            self.assertFalse(tools[name]['additionalProperties'])
        self.assertNotIn('cache-use', tools)
        self.assertIn('target', tools['check']['properties'])
        self.assertEqual(tools['cook_authorize']['properties']['supersedes']['type'], 'integer')
        self.assertEqual(invoke('cook_finalization_status', run_id=1)['state'], 'not_authorized')
        self.assertIn('missing', invoke('cook_authorize', run_id=1, error=True, structured=False))
        self.assertIn('full Git object ID', invoke('cook_finalize', run_id=1, error=True, structured=False,
                                                  source_commit='HEAD', target_after='a' * 40))
        self.assertIn('local branch', invoke('check', run_id=1, target='origin/main',
                                             error=True, structured=False))

        target = 'refs/heads/release'
        self.git('branch', 'release')
        target_before = self.git('rev-parse', target)
        (self.worktree / 'file').write_text('reviewed')
        self.git('add', 'file', checkout=self.worktree)
        source_tree = self.git('write-tree', checkout=self.worktree)
        cook_env = env | {'HC_TERMINAL_ID': 't1'}
        acknowledged = subprocess.check_output([ROOT / 'bin/ltc-launch-ack', '--db', self.db,
                                                self.labels['ltc.delivery']], cwd=self.worktree,
                                               env=cook_env, text=True, timeout=20)
        self.assertTrue(json.loads(acknowledged)['acknowledged'])

        def report(outcome, validation):
            output = subprocess.check_output([ROOT / 'bin/ltc-report', '--outcome', outcome,
                                              '--validation', validation], cwd=self.worktree,
                                             env=cook_env, text=True, timeout=20)
            return json.loads(output)['report_id']

        report_id = report('Reviewed', 'tests passed, source tree ' + source_tree)
        staged_check = invoke('check', run_id=1, target=target)
        self.assertEqual(staged_check['target_commit'], target_before)
        self.assertEqual(staged_check['worktree_head_tree'], self.git('rev-parse', target_before + '^{tree}'))
        self.assertNotEqual(staged_check['worktree_head_tree'], source_tree)
        authority = dict(run_id=1, report_id=report_id, approval='fixture-acceptance', source_tree=source_tree,
                         target=target, target_before=target_before)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_runs SET space='unrelated'")
        self.assertIn('current project Space', invoke('cook_authorize', error=True, structured=False, **authority))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE cook_runs SET space='sp1'")
        self.assertEqual(invoke('cook_authorize', **authority)['state'], 'authorized')

        cache = Path(self.managed_command('cache-create')['cache'])
        (cache / 'dependency').write_text('fixture')
        self.managed_command('cache-seal', '--recipe=fixture')
        self.git('commit', '-qm', 'reviewed', checkout=self.worktree)
        source = self.git('rev-parse', 'HEAD', checkout=self.worktree)
        self.git('switch', 'release')
        self.git('merge', '--ff-only', source)
        integrated_report = report('Integrated', f'{source} to {target} at {source}')
        check = invoke('check', run_id=1, target=target)
        self.assertEqual((check['target_commit'], check['worktree_commit']), (source, source))
        invoke('task_update', task_id=1, status='done')
        integration = dict(source_commit=source, target_after=source)
        self.assertIn('outside the assigned project', invoke('cook_finalize', run_id=999,
                                                           error=True, structured=False, **integration))
        with task_lock(self.db.resolve(), 1):
            busy = invoke('cook_finalize', run_id=1, error=True, **integration)
        self.assertEqual(busy['state'], 'busy')
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_launches SET generation=2')
        blocked = invoke('cook_finalize', run_id=1, error=True, **integration)
        self.assertEqual(blocked['state'], 'blocked')
        self.assertIn('different Cook or launch identity', blocked['reason'])
        self.assertEqual(invoke('cook_finalization_status', run_id=1)['state'], 'blocked')
        self.assertTrue(self.state.exists())
        self.assertTrue(self.worktree.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_launches SET generation=1')
        completed = invoke('cook_finalize', run_id=1, **integration)
        self.assertEqual(completed['state'], 'completed')
        self.assertEqual(invoke('cook_finalization_status', run_id=1), completed)
        self.assertEqual(invoke('cook_finalize', run_id=1, **integration), completed)
        self.assertEqual(invoke('cook_authorize', **authority), completed)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.worktree.exists())
        self.assertFalse(cache.exists())
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT id FROM cook_reports ORDER BY id').fetchall(),
                             [(report_id,), (integrated_report,)])


if __name__ == '__main__':
    unittest.main()
