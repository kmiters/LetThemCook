from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
USER_RULES = (ROOT / 'prompts/user-rules.md').read_text().strip()


class ChefTest(unittest.TestCase):
    def test_sync_routes_to_space_and_avoids_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'project-🍳'
            project.mkdir()
            subprocess.run(['git', 'init', '-q', str(project)], check=True)
            db = root / 'state.sqlite'
            subprocess.run([str(ROOT / 'bin/ltc-db'), '--db', str(db), 'project', 'add', 'app', str(project), '--space', 'sp1'], capture_output=True, check=True)
            app = root / 'herdr-app'
            app.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ['FAKE_STATE'])
if sys.argv[1] == 'ls':
    print(json.dumps({'spaces': [{'id':'sp1', 'machine':None, 'tabs':json.loads(state.read_text()) if state.exists() else []}]}))
else:
    args = sys.argv[2:]
    name = args[args.index('--name') + 1]
    state.write_text(json.dumps([{'id':'tab1', 'name':name}]))
    Path(os.environ['FAKE_ARGS']).write_text(json.dumps(args))
    print(json.dumps({'id':'tab1'}))
''')
            app.chmod(0o755)
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH'], FAKE_STATE=str(root / 'tabs'), FAKE_ARGS=str(root / 'args'))
            env.pop('LTC_USAGE_PROVENANCE', None)
            cmd = [str(ROOT / 'bin/ltc-chef'), '--db', str(db)]
            first = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(first.stdout)[0]['status'], 'started')
            args = json.loads((root / 'args').read_text())
            self.assertEqual(args[args.index('--name') + 1], '👨‍🍳 Chef @ app')
            argv = json.loads(args[args.index('--argv') + 1])
            self.assertEqual(Path(argv[2]).name, 'ltc_chef_codex.py')
            self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
            self.assertEqual(argv[argv.index('--ask-for-approval') + 1], 'never')
            self.assertNotIn('--approve-for-me', argv)
            self.assertNotIn('--dangerously-bypass-hook-trust', argv)
            self.assertIn('tui.fullscreen_transcript=true', argv)
            disabled = {argv[i + 1] for i, opt in enumerate(argv) if opt == '--disable'}
            self.assertTrue({'shell_tool', 'unified_exec', 'plugins', 'apps', 'computer_use'} <= disabled)
            self.assertTrue({'code_mode', 'code_mode_only'} <= disabled)
            self.assertNotIn('code_mode_host', disabled)
            self.assertIn('code_mode_host', [argv[i + 1] for i, opt in enumerate(argv) if opt == '--enable'])
            policy = next(v for v in argv if v.startswith('mcp_servers.ltc_chef='))
            self.assertIn('required=true', policy)
            self.assertIn('default_tools_approval_mode="approve"', policy)
            hook_configs = [argv[i + 1] for i, value in enumerate(argv[:-1])
                            if value == '-c' and argv[i + 1].startswith('hooks.')]
            usage_bin = Path(os.environ.get('LTC_TEST_USAGE_BIN', ROOT / 'bin'))
            with_usage = (usage_bin / 'ltc_usage_attribution.py').is_file()
            self.assertEqual(len(hook_configs), 4 if with_usage else 2)
            self.assertIn('{matcher="^(startup|resume)$"', hook_configs[0])
            if with_usage:
                self.assertLess(hook_configs[0].index('ltc_usage_provenance.py'),
                                hook_configs[0].index('ltc_chef_hooks.py'))
            self.assertIn('mcp__ltc_chef__', hook_configs[1])
            self.assertIn('async=true', hook_configs[1])
            self.assertIn(str(db.resolve()), hook_configs[0])
            self.assertIn('🍳', hook_configs[0])
            self.assertIn('Registry: ' + str(db.resolve()), argv[-1])
            self.assertEqual(argv[-1].count(USER_RULES), 1)
            self.assertLess(argv[-1].index(USER_RULES), argv[-1].index('# Assigned project'))
            self.assertIn('call `whatsup` with their language', argv[-1])
            self.assertIn('kanban and token usage footer', argv[-1])
            self.assertEqual(args[args.index('--focus') + 1], 'false')
            self.assertEqual(args[args.index('--space') + 1], 'sp1')
            self.assertEqual(args[args.index('--folder') + 1], str(project.resolve()))
            second = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(second.stdout)[0]['status'], 'migration_required')
            terminal = {'address': 'chef-fixture', 'cwd': str(project), 'created_ms': 1, 'state': 'live'}
            (root / 'tabs').write_text(json.dumps([{'id': 'tab1', 'name': '👨‍🍳 Chef @ app',
                                                   'terminals': [{'terminal': 'chef-fixture'}]}]))
            hc = root / 'hc'
            hc.write_text('#!/usr/bin/env python3\nimport os\nprint(os.environ["FAKE_TERMINAL"])\n')
            hc.chmod(0o755)
            verified_env = dict(env, HC_TERMINAL_ID='chef-fixture', FAKE_TERMINAL=json.dumps(terminal))
            subprocess.run(['python3', '-c',
                            'from ltc_chef_policy import Path, record; import sys; '
                            'record(Path(sys.argv[1]), 1, Path(sys.argv[2]), "sp1", "codex", None)',
                            str(db.resolve()), str(project.resolve())],
                           env=dict(verified_env, PYTHONPATH=str(ROOT / 'bin'), PYTHONDONTWRITEBYTECODE='1'),
                           check=True)
            current, = json.loads(subprocess.check_output(cmd, env=verified_env))
            self.assertEqual(current['status'], 'already_present')
            with closing(sqlite3.connect(db)) as conn, conn:
                version, = conn.execute('SELECT version FROM chef_policy_receipts').fetchone()
                conn.execute('UPDATE chef_policy_receipts SET version=1')
            legacy_receipt, = json.loads(subprocess.check_output(cmd, env=verified_env))
            self.assertEqual(legacy_receipt['status'], 'migration_required')
            with closing(sqlite3.connect(db)) as conn, conn:
                self.assertEqual(conn.execute('SELECT version FROM chef_policy_receipts').fetchone(), (1,))
                conn.execute('UPDATE chef_policy_receipts SET version=?', (version,))
            terminal['created_ms'] = 2
            reused, = json.loads(subprocess.check_output(cmd, env=dict(verified_env, FAKE_TERMINAL=json.dumps(terminal))))
            self.assertEqual(reused['status'], 'migration_required')
            resume = '619b8d99-b05b-4b04-9740-927fff06c91d'
            still_open = subprocess.run(cmd + ['--resume-session', resume, 'app'], env=verified_env,
                                        text=True, capture_output=True)
            self.assertEqual(still_open.returncode, 1)
            self.assertIn('--resume-session UUID', json.loads(still_open.stdout)[0]['action'])
            (root / 'tabs').write_text(json.dumps([{'id': 'legacy', 'name': 'Chef @ app'}]))
            legacy = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
            migration, = json.loads(legacy.stdout)
            self.assertEqual((migration['status'], migration['tabs']), ('migration_required', ['legacy']))
            self.assertIn('--resume-session UUID', migration['action'])
            (root / 'tabs').write_text('[]')
            subprocess.run(cmd + ['--use-codex-display-settings', 'app'], env=env, check=True, capture_output=True)
            args = json.loads((root / 'args').read_text())
            argv = json.loads(args[args.index('--argv') + 1])
            self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
            self.assertFalse(any(value.startswith('tui.') for value in argv))
            self.assertIn('hooks.SessionStart=', ' '.join(argv))

            # Persist the preference while Codex is live. Sync must leave its tab alone.
            registry = [str(ROOT / 'bin/ltc-db'), '--db', str(db)]
            subprocess.run(registry + ['project', 'update', 'app', '--chef-harness', 'claude'], check=True, capture_output=True)
            self.assertEqual(json.loads(subprocess.check_output(cmd, env=env))[0]['status'], 'migration_required')
            (root / 'claude').symlink_to('/usr/bin/false')
            (root / 'tabs').write_text('[]')
            (root / 'args').unlink()
            watcher = subprocess.Popen(cmd + ['--watch', '--interval', '1'], env=env, stdout=subprocess.PIPE)
            try:
                for _ in range(100):
                    if (root / 'args').exists():
                        break
                    time.sleep(.05)
                args = json.loads((root / 'args').read_text())
                argv = json.loads(args[args.index('--argv') + 1])
                self.assertEqual(argv[4], str(root / 'claude'))
                settings = json.loads(argv[argv.index('--settings') + 1])
                self.assertEqual(settings['tui'], 'fullscreen')
                self.assertEqual(settings['viewMode'], 'focus')
                self.assertEqual(settings['hooks']['SessionStart'][0]['matcher'], 'startup|resume')
                self.assertTrue(settings['hooks']['PostToolUse'][0]['hooks'][0]['async'])
                self.assertIn('Write', settings['permissions']['deny'])
                if with_usage:
                    self.assertIn('ltc_usage_provenance.py',
                                  settings['hooks']['SessionStart'][1]['hooks'][0]['command'])
                self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Grep,Glob')
                self.assertIn('--strict-mcp-config', argv)
                self.assertIn('--no-chrome', argv)
                self.assertNotIn('--dangerously-skip-permissions', argv)
                self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
                self.assertIn('mcp__ltc_chef__*', argv[argv.index('--allowedTools') + 1])
                servers = json.loads(argv[argv.index('--mcp-config') + 1])['mcpServers']
                self.assertEqual(list(servers), ['ltc_chef'])
                self.assertEqual(servers['ltc_chef']['args'][-3:], [str(db.resolve()), 'app', str(project.resolve())])
                self.assertEqual(argv[-2], '--')
                self.assertIn('Project name: app', argv[-1])
                self.assertEqual(argv[-1].count(USER_RULES), 1)
                self.assertIn('call `whatsup` with their language', argv[-1])
                self.assertIn('AGENTS.md', argv[-1])
                self.assertEqual(args[args.index('--folder') + 1], str(project.resolve()))
                self.assertNotIn('--task', args)
            finally:
                watcher.terminate()
                watcher.communicate(timeout=5)
            self.assertEqual(json.loads(subprocess.check_output(cmd, env=env))[0]['status'], 'migration_required')

            (root / 'tabs').write_text('[]')
            subprocess.run(cmd + ['--use-claude-display-settings', 'app'], env=env, check=True, capture_output=True)
            args = json.loads((root / 'args').read_text())
            argv = json.loads(args[args.index('--argv') + 1])
            settings = json.loads(argv[argv.index('--settings') + 1])
            self.assertNotIn('tui', settings)
            self.assertNotIn('viewMode', settings)
            self.assertIn('SessionStart', settings['hooks'])
            self.assertIn('PostToolUse', settings['hooks'])

            (root / 'tabs').write_text('[]')
            rejected = subprocess.run(cmd + ['--prompt-variant', 'short-v1'], env=env, capture_output=True)
            self.assertNotEqual(rejected.returncode, 0)
            variant = cmd + ['--use-claude-display-settings', '--prompt-variant', 'short-v1', 'app']
            short = json.loads(subprocess.check_output(variant, env=env))[0]
            args = json.loads((root / 'args').read_text())
            short_argv = json.loads(args[args.index('--argv') + 1])
            self.assertEqual(short_argv[:-1], argv[:-1])
            self.assertEqual(short['prompt_variant'], 'short-v1')
            self.assertEqual(short['argv_prompt_bytes'], len(short_argv[-1].encode('utf-8')))
            self.assertLess(short['argv_prompt_bytes'], len(argv[-1].encode('utf-8')))
            self.assertIn('Dispatch every deliverable and revision', short_argv[-1])
            self.assertIn('grant no permission', short_argv[-1])
            self.assertEqual(short_argv[-1].count(USER_RULES), 1)
            self.assertIn('Project name: app', short_argv[-1])
            guide = (ROOT / 'prompts/short-v1/events.md').read_bytes()
            self.assertIn(sha256(guide).hexdigest(), short_argv[-1])
            self.assertEqual(json.loads(subprocess.check_output(variant, env=env))[0]['status'], 'migration_required')
            for harness, resume_args in [('codex', ['resume', resume]), ('claude', ['--resume', resume])]:
                with self.subTest(harness=harness):
                    subprocess.run(registry + ['project', 'update', 'app', '--chef-harness', harness],
                                   check=True, capture_output=True)
                    (root / 'tabs').write_text('[]')
                    migrated, = json.loads(subprocess.check_output(
                        cmd + ['--prompt-variant', 'short-v1', '--resume-session', resume, 'app'], env=env))
                    self.assertEqual(migrated['status'], 'started')
                    args = json.loads((root / 'args').read_text())
                    argv = json.loads(args[args.index('--argv') + 1])
                    self.assertEqual(argv[-4:-2], resume_args)
                    self.assertEqual(argv[-1].count(USER_RULES), 1)
                    self.assertIn('Dispatch every deliverable and revision', argv[-1])

    def test_old_database_is_migrated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'old.sqlite'
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, path TEXT UNIQUE NOT NULL, description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                conn.execute("INSERT INTO projects (name,path) VALUES ('app','/tmp/app')")
            conn.close()
            result = subprocess.run([str(ROOT / 'bin/ltc-db'), '--db', str(db), 'project', 'update', 'app', '--space', 'sp1'], text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)['space'], 'sp1')


if __name__ == '__main__':
    unittest.main()
