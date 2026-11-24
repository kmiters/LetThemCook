import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from chef_fixture import bind_chef, CHEF_GET

ROOT = Path(__file__).resolve().parents[1]


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.project)], check=True)
        subprocess.run(['git', '-C', str(self.project), 'config', 'user.name', 'Test'], check=True)
        subprocess.run(['git', '-C', str(self.project), 'config', 'user.email', 'test@example.invalid'], check=True)
        (self.project / 'file').write_text('committed')
        subprocess.run(['git', '-C', str(self.project), 'add', 'file'], check=True)
        subprocess.run(['git', '-C', str(self.project), 'commit', '-qm', 'base'], check=True)
        self.worktree = self.root / 'worktree'
        subprocess.run(['git', '-C', str(self.project), 'worktree', 'add', '--detach', str(self.worktree)], capture_output=True, check=True)
        (self.worktree / 'file').write_text('unfinished work')
        self.db = self.root / 'state.sqlite'
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'], LTC_DB=str(self.db), HC_TERMINAL_ID='t-chef', HC_SESSION='session-x', TERMINAL_INFO=str(self.root / 'terminal.json'), HC_LOG=str(self.root / 'log'))
        self.env.pop('HC_SOCKET', None)
        subprocess.run([str(ROOT / 'bin/ltc-db'), 'project', 'add', 'app', str(self.project), '--space', 'sp1'], env=self.env, capture_output=True, check=True)
        subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'Test task', '--description', 'Preserve requirements', '--intent', 'User wording', '--acceptance', 'Pass criteria'], env=self.env, capture_output=True, check=True)
        with sqlite3.connect(self.db) as conn:
            token = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
            conn.execute("INSERT INTO cook_runs (task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state) VALUES (1,1,'sp1',?,'abc','t-old','session-x','task-1','default','started')", (str(self.worktree),))
        bind_chef(self.env, 'sp1')
        self.info = {'address':'t-old', 'state':'finished', 'labels':{'ltc.registry':token,'ltc.run':'1','ltc.task':'1','ltc.project':'1','herdr.space':'sp1'}}
        self.info_path = self.root / 'terminal.json'
        self.write_info()
        (self.root / 'codex').symlink_to('/usr/bin/false')
        hc = self.root / 'hc'
        hc.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
''' + CHEF_GET + '''with open(os.environ['HC_LOG'], 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'get': print(Path(os.environ['TERMINAL_INFO']).read_text())
elif sys.argv[1] == 'ls': print(json.dumps({'terminals': []}))
else: print(json.dumps({'address':'t-new', 'first_message':{'sent':True}}))
''')
        hc.chmod(0o755)

    def write_info(self):
        self.info_path.write_text(json.dumps(self.info))

    def call(self):
        return subprocess.run([str(ROOT / 'bin/ltc-resume'), '1'], env=self.env, text=True, capture_output=True)

    def test_resumes_same_worktree_and_preserves_changes(self):
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual((payload['previous_run_id'], payload['run_id'], payload['worktree']), (1, 2, str(self.worktree)))
        self.assertEqual((self.worktree / 'file').read_text(), 'unfinished work')
        calls = [json.loads(line) for line in (self.root / 'log').read_text().splitlines()]
        self.assertEqual([c[0] for c in calls], ['get', 'run'])
        options = calls[1][:calls[1].index('--')]
        self.assertIn('--no-notify', options)
        self.assertEqual(options[options.index('--parent') + 1], 't-chef')
        self.assertNotIn('hc send t-chef', calls[1][-1])
        codex_args = calls[1][calls[1].index('--') + 1:-1]
        self.assertIn('--approve-for-me', codex_args)
        self.assertNotIn('--ask-for-approval', codex_args)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', codex_args)
        self.assertEqual(calls[1][calls[1].index('--cwd') + 1], str(self.worktree))
        self.assertRegex(calls[1][calls[1].index('--name') + 1], r'^test-task-[a-f0-9]{8}$')
        self.assertIn('ltc.run=2', calls[1])
        self.assertIn('Preserve requirements', calls[1][-1])
        self.assertIn('## User request\nUser wording', calls[1][-1])
        self.assertIn('## Acceptance criteria\nPass criteria', calls[1][-1])
        self.assertNotIn('task show 1', calls[1][-1])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT terminal,launch_state,resumed_from FROM cook_runs WHERE id=2').fetchone(), ('t-new', 'started', 1))
        again = self.call()
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(json.loads(again.stderr)['run_id'], 2)
        self.assertEqual(sum(json.loads(line)[0] == 'run' for line in (self.root / 'log').read_text().splitlines()), 1)

    def test_resumes_pre_routing_registry_before_any_migration(self):
        # A historical run has a profile name, no routing columns, and its original labels.
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TABLE legacy (
                id INTEGER PRIMARY KEY, task_id INTEGER, project_id INTEGER, space TEXT,
                worktree TEXT, base TEXT, terminal TEXT, hc_session TEXT, name TEXT,
                profile TEXT, launch_state TEXT, detail TEXT, created_at TEXT, updated_at TEXT)""")
            conn.execute("""INSERT INTO legacy SELECT id, task_id, project_id, space, worktree,
                base, terminal, hc_session, name, profile, launch_state, detail, created_at,
                updated_at FROM cook_runs""")
            conn.execute('DROP TABLE cook_runs')
            conn.execute('ALTER TABLE legacy RENAME TO cook_runs')
        config = {
            'default_harness': 'pi', 'profiles': {'default': {'model': 'gpt-6.2-sol', 'reasoning_effort': 'low'}},
            'prompts': {'cook': str(ROOT / 'prompts/cook.md')},
        }
        path = self.root / 'legacy-config.json'
        path.write_text(json.dumps(config))
        result = subprocess.run([str(ROOT / 'bin/ltc-resume'), '1', '--config', str(path)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute('SELECT id, harness, model, reasoning_effort, role FROM cook_runs ORDER BY id').fetchall()
        self.assertEqual(rows, [(1, None, None, None, 'generic'), (2, 'codex', 'gpt-6.2-sol', 'low', 'generic')])

    def test_refuses_live_mismatched_and_missing_terminal(self):
        for state, task in [('live', '1'), ('finished', 'wrong')]:
            self.info['state'] = state
            self.info['labels']['ltc.task'] = task
            self.write_info()
            self.assertNotEqual(self.call().returncode, 0)
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_runs SET terminal=NULL WHERE id=1')
        self.assertNotEqual(self.call().returncode, 0)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cook_runs').fetchone()[0], 1)
        self.assertEqual((self.worktree / 'file').read_text(), 'unfinished work')

    def test_refuses_worktree_from_different_project(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE cook_runs SET worktree=? WHERE id=1', (str(self.project),))
        self.assertNotEqual(self.call().returncode, 0)

    def test_live_done_diagnosis_requires_identity_and_preserves_work_until_exit(self):
        (self.worktree / 'local').write_text('untracked work')
        self.info.update(state='live', status={'state': 'done'})
        self.info['labels']['ltc.task'] = 'other'
        self.write_info()
        mismatched = self.call()
        self.assertIn('identity does not match', mismatched.stderr)
        self.assertNotIn('mail_send', mismatched.stderr)

        self.info['labels']['ltc.task'] = '1'
        self.write_info()
        live_done = self.call()
        self.assertNotEqual(live_done.returncode, 0)
        self.assertIn('still live (agent done)', live_done.stderr)
        self.assertIn('mail_send', live_done.stderr)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cook_runs').fetchone()[0], 1)
        calls = [json.loads(line)[0] for line in (self.root / 'log').read_text().splitlines()]
        self.assertEqual(calls, ['get', 'get'])

        self.info['state'] = 'finished'
        self.write_info()
        # Simulate another CLI invocation holding the same per-task lock.
        lock_path = self.db.with_name(self.db.name + '.launch-locks') / '1'
        with lock_path.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            concurrent = self.call()
            self.assertNotEqual(concurrent.returncode, 0)
            self.assertEqual(json.loads(concurrent.stderr)['error'], 'launch_in_progress')

        resumed = self.call()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual((self.worktree / 'file').read_text(), 'unfinished work')
        self.assertEqual((self.worktree / 'local').read_text(), 'untracked work')
        calls = [json.loads(line)[0] for line in (self.root / 'log').read_text().splitlines()]
        self.assertEqual(calls, ['get', 'get', 'get', 'run'])

    def test_resume_compacts_repeated_sections_without_losing_text(self):
        shared = 'A long identical requirement that must remain recoverable in both sections.'
        with sqlite3.connect(self.db) as conn:
            conn.execute('UPDATE task_briefs SET intent=?, scope=? WHERE task_id=1', (shared, shared))
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / 'log').read_text().splitlines()]
        prompt = calls[1][-1]
        self.assertEqual(prompt.count(shared), 1)
        self.assertIn('## Scope\nSame text as User request above.', prompt)
        self.assertIn('## Acceptance criteria\nPass criteria', prompt)


if __name__ == '__main__':
    unittest.main()
