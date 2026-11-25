import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from ltc_cook_control import get_run, run_identity
from ltc_finalization import migrate
from ltc_launch import reserve, setup


class StatusTest(unittest.TestCase):
    def test_status_reconciles_identity_and_handles_herdr_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'registry.sqlite'
            env = dict(os.environ, LTC_DB=str(db), PATH=str(root) + os.pathsep + os.environ['PATH'], HC_SOCKET='/wrong')
            for name in ('app', 'other'):
                path = root / name
                path.mkdir()
                subprocess.run(['git', 'init', '-q', str(path)], check=True)
                subprocess.run([str(ROOT / 'bin/ltc-db'), 'project', 'add', name, str(path), '--space', 'sp-' + name], env=env, capture_output=True, check=True)
                subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', name, name + ' task'], env=env, capture_output=True, check=True)
            with sqlite3.connect(db) as conn:
                token = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
                for i in range(1, 4):
                    conn.execute("INSERT INTO cook_runs (task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state) VALUES (1,1,'sp-app',?, 'abc', ?, 'session-x', ?, 'default', 'started')", (f'/work{i}', f't{i}', f'task-{i}'))
                conn.execute("INSERT INTO cook_runs (task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state) VALUES (2,2,'sp-other','/other','abc','t4','session-y','other','default','started')")
            hc = root / 'hc'
            hc.write_text('''#!/usr/bin/env python3
import json, os, sys
if os.environ.get('HC_SOCKET') or os.environ.get('HC_SESSION') != 'session-x': sys.exit(1)
t = sys.argv[-1]
if t == 't3': sys.exit(1)
labels = {'ltc.registry':os.environ['TOKEN'], 'ltc.run':t[1:], 'ltc.task':'1', 'ltc.project':'1', 'herdr.space':'sp-app'}
if t == 't2': labels['ltc.task'] = 'wrong'
print(json.dumps({'address':t,'state':'live','status':{'state':'working'},'labels':labels}))
''')
            hc.chmod(0o755)
            env['TOKEN'] = token
            cmd = [str(ROOT / 'bin/ltc-status'), 'app']
            output = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
            report = json.loads(output.stdout)
            self.assertEqual(report['project']['name'], 'app')
            self.assertEqual([t['title'] for t in report['tasks']], ['app task'])
            runs = report['runs']
            self.assertEqual(len(runs), 3)
            self.assertEqual(runs[0]['terminal_status'], {'state':'live', 'agent':'working'})
            self.assertEqual(runs[1]['terminal_status'], {'state':'unknown', 'reason':'identity_mismatch'})
            self.assertEqual(runs[2]['terminal_status'], {'state':'unknown', 'reason':'herdr_unavailable_or_terminal_missing'})
            self.assertEqual(runs[2]['worktree'], '/work3')

    def test_default_omits_only_verified_old_finished_runs_and_reports_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'db'
            project = root / 'repo'
            project.mkdir()
            subprocess.run(['git', 'init', '-q', str(project)], check=True)
            env = dict(os.environ, LTC_DB=str(db), PATH=str(root) + os.pathsep + os.environ['PATH'])
            subprocess.run([str(ROOT / 'bin/ltc-db'), 'project', 'add', 'app', str(project), '--space', 'sp'], env=env, capture_output=True, check=True)
            subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'Task'], env=env, capture_output=True, check=True)
            with sqlite3.connect(db) as conn:
                env['TOKEN'] = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
                for i in range(1, 4):
                    conn.execute("INSERT INTO cook_runs (task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state) VALUES (1,1,'sp',?,'x',?,'s','n','default','started')", (str(i), 't'+str(i)))
            hc = root / 'hc'
            hc.write_text('''#!/usr/bin/env python3
import json, os, sys
t = sys.argv[-1]; n = t[1:]
if n == '2': sys.exit(1)
print(json.dumps({'address': t, 'state': 'finished', 'labels': {'ltc.registry': os.environ['TOKEN'], 'ltc.run': n, 'ltc.task':'1', 'ltc.project':'1', 'herdr.space':'sp'}}))
''')
            hc.chmod(0o755)
            def status(*args):
                return json.loads(subprocess.run([str(ROOT / 'bin/ltc-status'), *args, 'app'], env=env, capture_output=True, text=True, check=True).stdout)
            default, full = status(), status('--all')
            self.assertEqual([r['id'] for r in default['runs']], [2, 3])
            self.assertEqual(default['runs'][0]['terminal_status']['state'], 'unknown')
            self.assertEqual(default['omitted']['runs'], 1)
            self.assertEqual([r['id'] for r in full['runs']], [1, 2, 3])
            pending = status('--pending-close')
            self.assertEqual([r['id'] for r in pending['runs']], [1, 3])
            self.assertEqual(pending['omitted']['runs'], 1)
            with sqlite3.connect(db) as conn:
                conn.execute('CREATE TABLE closed_runs (run_id INTEGER PRIMARY KEY)')
                conn.execute('INSERT INTO closed_runs VALUES (1)')
                conn.execute("UPDATE tasks SET status='done' WHERE id=1")
            pending = status('--pending-close')
            self.assertEqual([r['id'] for r in pending['runs']], [3])
            self.assertEqual([t['id'] for t in pending['tasks']], [1])

    def test_missing_registry_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'missing.sqlite'
            env = dict(os.environ, LTC_DB=str(db))
            result = subprocess.run([str(ROOT / 'bin/ltc-status'), 'app'], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(db.exists())

    def test_pending_close_exposes_prior_attempt_without_current_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, project = root / 'db', root / 'repo'
            project.mkdir()
            subprocess.run(['git', 'init', '-q', str(project)], check=True)
            env = dict(os.environ, LTC_DB=str(db), PATH=str(root) + os.pathsep + os.environ['PATH'])
            subprocess.run([str(ROOT / 'bin/ltc-db'), 'project', 'add', 'app', str(project), '--space', 'sp'], env=env, capture_output=True, check=True)
            subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'Task'], env=env, capture_output=True, check=True)
            with sqlite3.connect(db) as conn:
                conn.row_factory = sqlite3.Row
                env['TOKEN'] = conn.execute('SELECT token FROM registry_identity').fetchone()[0]
                conn.execute("""INSERT INTO cook_runs(task_id,project_id,space,worktree,base,terminal,hc_session,name,profile,launch_state)
                    VALUES (1,1,'sp','/work','x',NULL,'session','task','default','starting')""")
                setup(conn)
                reserve(conn, 1, 'a' * 32, 'task', {}, [], 2, None, None)
                conn.execute("INSERT INTO cook_start_attempts(run_id,generation,delivery,terminal,state) VALUES (1,1,?,'old','refused_unstarted')", ('a' * 32,))
            hc = root / 'hc'
            hc.write_text('''#!/usr/bin/env python3
import json, os, sys
if os.environ.get('OLD_ABSENT'): sys.exit(3)
labels = {'ltc.registry':os.environ['TOKEN'],'ltc.run':'1','ltc.task':'1','ltc.project':'1',
          'herdr.space':'sp','ltc.generation':os.environ.get('GEN','1'),'ltc.delivery':'a'*32}
print(json.dumps({'address':'old','state':'finished','cwd':'/work','labels':labels}))
''')
            hc.chmod(0o755)
            def status(*args):
                return json.loads(subprocess.run([str(ROOT / 'bin/ltc-status'), *args, 'app'], env=env, capture_output=True, text=True, check=True).stdout)
            pending = status('--pending-close')
            self.assertEqual(pending['runs'], [])
            self.assertEqual([a['run_id'] for a in pending['attempts']], [1])
            self.assertEqual(pending['attempts'][0]['task_id'], 1)
            self.assertEqual(pending['attempts'][0]['terminal_status']['state'], 'finished')
            self.assertEqual([task['id'] for task in pending['tasks']], [1])
            env['GEN'] = 'wrong'
            self.assertEqual(status('--pending-close')['attempts'], [])
            self.assertEqual(status('--all')['attempts'][0]['terminal_status']['reason'], 'identity_mismatch')
            with sqlite3.connect(db) as conn:
                conn.row_factory = sqlite3.Row
                migrate(conn)
                previous = get_run(conn, 1) | {'terminal': 'old'}
                entry = {'run': run_identity(previous, str(project)), 'generation': 1, 'delivery': 'a' * 32}
                conn.execute('INSERT INTO refused_terminal_closures(run_id,generation,identity,closed_at) VALUES (1,1,?,CURRENT_TIMESTAMP)',
                             (json.dumps(entry, sort_keys=True),))
            env['GEN'] = '1'
            self.assertEqual(status('--all')['attempts'][0]['terminal_status']['reason'], 'closed_attempt_still_present')
            env['OLD_ABSENT'] = '1'
            self.assertEqual(status('--pending-close')['attempts'], [])
            self.assertEqual(status('--all')['attempts'][0]['terminal_status']['state'], 'closed')
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE refused_terminal_closures SET identity='{}'")
            self.assertEqual(status('--all')['attempts'][0]['terminal_status']['reason'], 'attempt_receipt_mismatch')


if __name__ == '__main__':
    unittest.main()
