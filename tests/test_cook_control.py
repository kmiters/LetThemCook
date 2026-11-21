import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from ltc_worktree import WEEK, git_dir, record_creation

WEEK_NS = WEEK * 10**9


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
state = Path(os.environ['STATE'])
log = Path(os.environ['LOG'])
with log.open('a') as f: f.write(json.dumps({'args':sys.argv[1:], 'session':os.environ.get('HC_SESSION'), 'socket':os.environ.get('HC_SOCKET')}) + '\\n')
if sys.argv[1] == 'get':
    if not state.exists(): sys.exit(int(os.environ.get('MISSING_HC_EXIT', '3')))
    print(state.read_text())
elif sys.argv[1] == 'kill':
    data = json.loads(state.read_text()); data['state'] = 'finished'; state.write_text(json.dumps(data))
elif sys.argv[1] == 'rm':
    if os.environ.get('FAIL_RM'): sys.exit(1)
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

if path.endswith('/ltc_cook_control.py'):
    sys.exit(control.main())
runpy.run_path(path, run_name='__main__')
"""
            cmd = [sys.executable, '-c', script, path,
                   '' if now is None else str(now), interrupt_after or '', *args]
        return subprocess.run(cmd, env=self.env, text=True, capture_output=True)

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
            conn.execute('CREATE TABLE removed_worktrees (run_id INTEGER PRIMARY KEY, worktree TEXT)')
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


if __name__ == '__main__':
    unittest.main()
