import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from chef_fixture import bind_chef, CHEF_GET

ROOT = Path(__file__).resolve().parents[1]


class WrappersTest(unittest.TestCase):
    def test_project_registration_and_cook_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / 'repo with spaces'
            project.mkdir()
            subprocess.run(['git', 'init', '-q', str(project)], check=True)
            subprocess.run(['git', '-C', str(project), 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', str(project), 'config', 'user.email', 'test@example.invalid'], check=True)
            (project / 'file').write_text('original')
            subprocess.run(['git', '-C', str(project), 'add', 'file'], check=True)
            subprocess.run(['git', '-C', str(project), 'commit', '-qm', 'base'], check=True)
            app = root / 'herdr-app'
            app.write_text('''#!/usr/bin/env python3
import json, sys
if sys.argv[1] == 'ls': print(json.dumps({'spaces':[{'id':'sp1','machine':None,'tabs':[]}]}))
else: print(json.dumps({'id':'tab1'}))
''')
            app.chmod(0o755)
            (root / 'codex').symlink_to('/usr/bin/false')
            hc = root / 'hc'
            hc.write_text('''#!/usr/bin/env python3
import json, os, sys
''' + CHEF_GET + '''open(os.environ['HC_ARGS'], 'w').write(json.dumps(sys.argv[1:]))
print(json.dumps({'address':'t-cook'}))
''')
            hc.chmod(0o755)
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH'], LTC_DB=str(root / 'registry.sqlite'), HC_TERMINAL_ID='t-chef', HC_ARGS=str(root / 'hc-args'))
            subprocess.run([str(ROOT / 'bin/ltc-project'), 'app', str(project), 'sp1'], env=env, text=True, capture_output=True, check=True)
            env.pop('HC_SOCKET', None)
            env['HC_SESSION'] = 'default'
            bind_chef(env, 'sp1')
            added = subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'Task title', '--description', 'Legacy note', '--intent', 'User request', '--context', 'Background', '--scope', 'Only this', '--acceptance', 'Acceptance criteria', '--checks', 'Tests'], env=env, text=True, capture_output=True, check=True)
            task_id = str(json.loads(added.stdout)['id'])
            result = subprocess.run([str(ROOT / 'bin/ltc-cook'), 'app', task_id], env=env, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)['herdr']['address'], 't-cook')
            args = json.loads((root / 'hc-args').read_text())
            codex_args = args[args.index('--') + 1:-1]
            self.assertIn('--approve-for-me', codex_args)
            self.assertNotIn('--ask-for-approval', codex_args)
            self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', codex_args)
            self.assertRegex(args[args.index('--name') + 1], r'^task-title-[a-f0-9]{8}$')
            self.assertEqual(Path(json.loads(result.stdout)['worktree']).name, 'task-' + task_id)
            self.assertLess(args.index('--parent'), args.index('--'))
            self.assertEqual(args[args.index('--parent') + 1], 't-chef')
            for fragment in ('## User request\nUser request', '## Context\nBackground', '## Scope\nOnly this', '## Acceptance criteria\nAcceptance criteria', '## Verification\nTests', '## Additional notes\nLegacy note'):
                self.assertIn(fragment, args[-1])
            self.assertIn('ltc-report', args[-1])
            self.assertNotIn('hc send t-chef', args[-1])
            self.assertIn('--no-notify', args[:args.index('--')])
            self.assertIn('ltc.run=1', args)
            self.assertIn('ltc.task=1', args)
            self.assertIn('ltc.project=1', args)
            self.assertTrue(any(arg.startswith('ltc.registry=') for arg in args))
            run_id = json.loads(result.stdout)['run_id']
            runs = subprocess.run([str(ROOT / 'bin/ltc-db'), 'run', 'list', '--task', task_id], env=env, text=True, capture_output=True, check=True)
            row = json.loads(runs.stdout)[0]
            self.assertEqual((row['id'], row['task_id'], row['project'], row['terminal'], row['launch_state']), (run_id, int(task_id), 'app', 't-cook', 'started'))
            self.assertEqual(row['space'], 'sp1')
            self.assertEqual(row['name'], 'task-' + task_id)
            self.assertEqual(row['hc_session'], 'default')
            self.assertTrue(Path(row['worktree']).is_dir())
            self.assertEqual(len(row['base']), 40)
            duplicate = subprocess.run([str(ROOT / 'bin/ltc-cook'), 'app', task_id, 'retry'],
                                       env=env, text=True, capture_output=True)
            failure = json.loads(duplicate.stderr)
            self.assertEqual(failure['run_id'], run_id)
            self.assertEqual(failure['worktree'], row['worktree'])
            self.assertFalse(Path(row['worktree']).with_name('retry').exists())
            added = subprocess.run([str(ROOT / 'bin/ltc-db'), 'task', 'add', 'app', 'Delivery fixture'],
                                   env=env, text=True, capture_output=True, check=True)
            other_task = str(json.loads(added.stdout)['id'])
            hc.write_text("#!/bin/sh\nif [ \"$1\" = get ]; then echo \"$TEST_CHEF\"; exit 0; fi\nprintf '%s\\n' '{\"address\":\"t-second\",\"first_message\":{\"sent\":false,\"reason\":\"not ready\"}}'\n")
            delivery = subprocess.run([str(ROOT / 'bin/ltc-cook'), 'app', other_task, 'third'], env=env, text=True, capture_output=True, check=True)
            show = subprocess.run([str(ROOT / 'bin/ltc-db'), 'run', 'show', str(json.loads(delivery.stdout)['run_id'])], env=env, text=True, capture_output=True, check=True)
            row = json.loads(show.stdout)
            self.assertEqual((row['launch_state'], row['terminal']), ('delivery_failed', 't-second'))

    def test_cook_requires_chef_terminal(self):
        env = dict(os.environ)
        env.pop('HC_TERMINAL_ID', None)
        result = subprocess.run([str(ROOT / 'bin/ltc-cook'), 'app', '1'], env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('HC_TERMINAL_ID', result.stderr)


if __name__ == '__main__':
    unittest.main()
