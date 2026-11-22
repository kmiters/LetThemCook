from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Both sides of the local Herdr protocol. No windows, model processes or watchers are started.
DESKTOP = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ['DESKTOP_STATE'])
spaces = json.loads(state.read_text())
args = sys.argv[1:]
if args == ['--version']:
    print('herdr-app test-version')
    sys.exit()
if args == ['ls']:
    if os.environ.get('WINDOW_CLOSED'): sys.exit('window closed')
    print(json.dumps({'spaces': spaces}))
    sys.exit()
assert args[0] == 'do'
fields = dict(zip(args[2::2], args[3::2]))
assert fields['--focus'] == 'false'
if os.environ.get('FAIL_BEFORE') == args[1]: sys.exit('dispatch failed')
if args[1] == 'space.new':
    assert fields['--machine'] == ''
    sid = 's' + str(len(spaces) + 1)
    spaces.append({'id': sid, 'name': fields['--name'], 'machine': None,
                   'folder': fields['--folder'], 'tabs': []})
    result = {'space': sid}
else:
    assert args[1] == 'tab.new'
    space = next(s for s in spaces if s['id'] == fields['--space'])
    tab = 'tab-' + space['id']
    space['tabs'].append({'id': tab, 'name': fields['--name'], 'launch': fields,
                          'terminals': [{'terminal': 'term-' + tab}]})
    result = {'space': space['id'], 'tab': tab}
state.write_text(json.dumps(spaces))
if os.environ.get('LOSE_REPLY') == args[1]: sys.exit('response lost')
print(json.dumps(result))
"""

CORE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ['CORE_STATE'])
terminals = json.loads(state.read_text())
args = sys.argv[1:]
if args == ['--version']:
    print('hc test-version')
elif args[0] == 'get':
    if args[1] not in terminals: sys.exit(3)
    print(json.dumps(terminals[args[1]]))
elif args[0] == 'label':
    terminals[args[1]]['labels'].update(field.split('=', 1) for field in args[2:])
    state.write_text(json.dumps(terminals))
elif args[0] == 'run':
    assert '--no-parent' in args and 'ltc_watch.py' in ' '.join(args)
    print('{}')
elif args[:3] == ['send', '--if', 'idle']:
    terminal = terminals[args[3]]
    if terminal.get('busy'): sys.exit(1)
    terminal.setdefault('messages', []).append(args[4])
    state.write_text(json.dumps(terminals))
else:
    sys.exit('unexpected hc command')
"""


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.install = self.tmp / 'LTC clone'
        self.project = self.tmp / 'App Design'
        for path in (self.install, self.project):
            subprocess.run(['git', '-c', 'advice.detachedHead=false', 'clone', '--quiet', '--no-local',
                            '--depth=1', str(ROOT), str(path)],
                           check=True)
        # Overlay precisely the working copy under test onto a committed clone with a fresh registry.
        for directory in ('bin', 'prompts'):
            shutil.copytree(ROOT / directory, self.install / directory, dirs_exist_ok=True)
        for file in ('AGENTS.md', 'CLAUDE.md', 'README.md', 'docs/setup.md'):
            shutil.copy2(ROOT / file, self.install / file)
        self.db = self.install / '.letthemcook/registry.sqlite3'
        self.desktop = self.tmp / 'desktop.json'
        self.core = self.tmp / 'core.json'
        self.other = {'id': 'other', 'folder': str(self.tmp), 'name': 'Other',
                      'tabs': [{'name': 'Chef @ other', 'id': 'other-tab'}]}
        self.desktop.write_text(json.dumps([self.other]))
        self.core.write_text('{}')
        commands = self.tmp / 'commands'
        commands.mkdir()
        for name, code in [('herdr-app', DESKTOP), ('hc', CORE), ('codex', '#!/bin/sh\necho codex-test'),
                           ('claude', '#!/bin/sh\necho claude-test')]:
            path = commands / name
            path.write_text(code)
            path.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{commands}:/usr/bin:/bin', DESKTOP_STATE=str(self.desktop),
                        CORE_STATE=str(self.core), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='Onboarding test', GIT_AUTHOR_EMAIL='author@example.invalid',
                        GIT_COMMITTER_NAME='Onboarding test', GIT_COMMITTER_EMAIL='committer@example.invalid')
        for key in ('HC_TERMINAL_ID', 'HC_SESSION', 'HC_SOCKET', 'LTC_DB'):
            self.env.pop(key, None)

    def call(self, binary, *args, address=None, error=None, **extra):
        env = dict(self.env, **extra)
        if address:
            env['HC_TERMINAL_ID'] = address
        result = subprocess.run([self.install / 'bin' / binary, *args], text=True, capture_output=True,
                                env=env, cwd=self.install, timeout=30)
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def onboard(self, *args, **kwargs):
        return self.call('ltc-onboard', *args, **kwargs)

    def spaces(self):
        return json.loads(self.desktop.read_text())

    def bind(self, space, name):
        tab = space['tabs'][0]
        address = tab['terminals'][0]['terminal']
        terminals = json.loads(self.core.read_text())
        terminals[address] = {'address': address, 'state': 'live', 'labels': {'herdr.space': space['id']}}
        self.core.write_text(json.dumps(terminals))
        self.call('ltc-watch', 'start', name, address=address)
        self.call('ltc-status', name, address=address)
        return address

    def boss(self):
        self.onboard('root', '--harness', 'codex')
        return self.bind(self.spaces()[1], 'LetThemCook')

    def boss_rpc(self, address, method, env=None, **params):
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        result = subprocess.run([sys.executable, '-I', str(self.install / 'bin/ltc_chef_tools.py'),
                                 'codex', str(self.db), 'LetThemCook', str(self.install)],
                                input=json.dumps(request) + '\n', capture_output=True, text=True,
                                check=True, timeout=15, env=dict(self.env, HC_TERMINAL_ID=address, **(env or {})))
        return json.loads(result.stdout)['result']

    def git(self, path, *args):
        return subprocess.check_output(['git', '-C', str(path), *args], env=self.env, text=True).strip()

    def flow(self, harness):
        args = ('root', '--harness', harness, '--language', 'Polish')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.onboard(*args), range(2)))
        self.assertEqual([r['status'] for r in results], ['awaiting_registration'] * 2)
        self.assertEqual(len(self.spaces()), 2)
        root = self.spaces()[1]
        self.assertEqual(len(root['tabs']), 1)
        tab = root['tabs'][0]
        self.assertEqual(tab['name'], 'Boss @ Let Them Cook')
        self.assertTrue(all(r['tab'] == tab['name'] and 'Open the Boss tab' in r['next'] for r in results))
        self.assertEqual(tab['launch']['--folder'], str(self.install))

        def prompt(tab):
            launch = tab['launch']
            argv = json.loads(launch['--argv'])
            if harness == 'codex':
                self.assertEqual(Path(argv[2]).name, 'ltc_chef_codex.py')
            else:
                self.assertEqual(Path(argv[4]).name, harness)
            self.assertNotIn('--task', launch)
            self.assertEqual(argv[-2], '--')
            rules = (self.install / 'prompts/user-rules.md').read_text().strip()
            self.assertEqual(argv[-1].count(rules), 1)
            return argv[-1]

        self.assertTrue(prompt(tab).startswith('# Boss\n'))
        self.assertIn('You are the Boss for this project only.', prompt(tab))
        self.assertIn('What would you like to cook up?', prompt(tab))
        self.assertIn('Which folder is your project in?', prompt(tab))
        self.assertIn('every onboarding question in English, including follow-up questions', prompt(tab))
        self.assertNotIn('Co chcesz teraz upichcić?', prompt(tab))
        self.assertIn('ltc-watch start PROJECT', prompt(tab))
        goal = "Sprawdź przycisk ‘Zapisz’\n$(touch unsafe) & wersję roboczą"
        target = ('project', '--goal', goal, '--', str(self.project))
        self.onboard(*target, error='No Chef bound')
        chef = self.bind(root, 'LetThemCook')
        handoff = self.onboard('receive', 'LetThemCook', address=chef)
        self.assertEqual(handoff['greeting_language'], 'Polish')
        self.assertEqual(handoff['question_language'], 'English')
        self.assertEqual(self.onboard(*args)['status'], 'bound')
        self.onboard(*target, address='other-terminal', error='does not match')
        self.assertEqual(self.onboard(*target, address=chef)['status'], 'awaiting_registration')
        self.assertEqual(self.onboard(*target, address=chef)['status'], 'awaiting_registration')
        other, root, project = self.spaces()
        self.assertEqual(other, self.other)
        project_tab, = project['tabs']
        self.assertEqual(project_tab['name'], '👨‍🍳 Chef @ App Design')
        self.assertIn('You are the Chef for this project only.', prompt(project_tab))
        self.assertNotIn('# Boss\n', prompt(project_tab))
        self.assertEqual(project_tab['launch']['--folder'], str(self.project))
        self.assertIn('receive PROJECT', prompt(project_tab))
        self.assertNotIn('What would you like to cook up?', prompt(project_tab))
        project_chef = self.bind(project, 'App Design')
        self.onboard('receive', 'App Design', address=chef, error='does not match')
        self.assertEqual(self.onboard('receive', 'App Design', address=project_chef), {'goal': goal})
        self.assertEqual(self.onboard(*target, address=chef)['status'], 'bound')
        self.assertEqual(len(self.call('ltc-db', 'project', 'list')), 2)
        self.assertEqual(self.call('ltc-db', 'task', 'list'), [])
        self.assertEqual(self.call('ltc-db', 'run', 'list'), [])
        self.assertEqual(self.call('ltc-chef', 'LetThemCook')[0]['status'], 'migration_required')
        self.assertNotIn('messages', self.core.read_text())

    def test_codex_conversation(self):
        self.flow('codex')

    def test_claude_conversation(self):
        self.flow('claude')

    def test_missing_dependencies_closed_window_and_invalid_paths(self):
        self.onboard('root', '--harness', 'claude', WINDOW_CLOSED='1', error='Open Herdr Desktop')
        (self.tmp / 'commands/claude').unlink()
        self.onboard('root', '--harness', 'claude', error='Missing command: claude')
        self.onboard('project', '--goal', 'goal', '', error='Choose a project folder')
        self.onboard('project', '--goal', 'goal', str(self.tmp / 'missing'), error='existing Git project')
        self.onboard('project', '--goal', 'goal', str(self.project / 'bin'), error='top folder')
        empty = self.tmp / 'empty'
        subprocess.run(['git', 'init', '-q', str(empty)], check=True)
        self.onboard('project', '--goal', 'goal', str(empty), error='first Git commit')
        self.assertFalse((empty / '.git/refs/heads/main').exists())
        self.assertEqual(self.spaces(), [self.other])

    def test_boss_launcher_selects_installation_by_checkout(self):
        local = {'id': 'manual', 'folder': str(self.install), 'name': 'Kitchen', 'tabs': []}
        self.desktop.write_text(json.dumps([self.other, local]))
        self.call('ltc-db', 'project', 'add', 'LetThemCook', str(self.project), '--space', self.other['id'])
        self.call('ltc-boss', error='LetThemCook is not registered')
        self.call('ltc-db', 'project', 'add', 'Kitchen Tools', str(self.install), '--space', local['id'],
                  '--chef-harness', 'claude')
        session = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        result, = self.call('ltc-boss', '--resume-session', session, '--prompt-variant', 'short-v1')
        self.assertEqual((result['project'], result['status'], result['harness']), ('Kitchen Tools', 'started', 'claude'))
        self.assertIn('Boss registration', result['readiness'])
        other, installation = self.spaces()
        self.assertEqual(other, self.other)
        tab, = installation['tabs']
        self.assertEqual(tab['name'], 'Boss @ Let Them Cook')
        argv = json.loads(tab['launch']['--argv'])
        self.assertEqual(argv[-4:-2], ['--resume', session])
        self.assertTrue(argv[-1].startswith('# Boss\n'))
        self.assertIn('Dispatch every deliverable and revision', argv[-1])
        result, = self.call('ltc-chef', 'Kitchen Tools')
        self.assertEqual(result['status'], 'migration_required')
        self.assertIn('ltc-boss --resume-session UUID', result['action'])
        self.assertEqual(self.spaces()[1]['tabs'], [tab])

    def test_manual_legacy_tab_receives_handoff_only_after_binding(self):
        local = {'id': 'manual', 'folder': str(self.install), 'name': 'Kitchen', 'tabs': []}
        self.desktop.write_text(json.dumps([self.other, local]))
        self.call('ltc-db', 'project', 'add', 'LetThemCook', str(self.install), '--space', local['id'])
        self.call('ltc-chef', 'LetThemCook')
        spaces = self.spaces()
        tab = spaces[1]['tabs'][0]
        self.assertEqual(tab['name'], 'Boss @ Let Them Cook')
        prompt = json.loads(tab['launch']['--argv'])[-1]
        self.assertIn('You are the Boss for this project only.', prompt)
        self.assertNotIn('What would you like to cook up?', prompt)
        tab['name'] = '👨‍🍳 Chef @ LetThemCook'
        self.desktop.write_text(json.dumps(spaces))
        args = ('root', '--harness', 'claude')
        result = self.onboard(*args)
        self.assertEqual(result['tab'], '👨‍🍳 Chef @ LetThemCook')
        self.assertEqual(result['status'], 'awaiting_registration')
        self.assertIn('trust', result['next'])
        self.assertEqual(self.core.read_text(), '{}')
        chef = self.bind(self.spaces()[1], 'LetThemCook')
        terminals = json.loads(self.core.read_text())
        terminals[chef]['busy'] = True
        self.core.write_text(json.dumps(terminals))
        self.assertIn('retry setup', self.onboard(*args)['next'].lower())
        terminals[chef]['busy'] = False
        self.core.write_text(json.dumps(terminals))
        self.assertEqual(self.onboard(*args)['status'], 'bound')
        self.onboard(*args)
        message, = json.loads(self.core.read_text())[chef]['messages']
        self.assertIn('You are the Boss.', message)
        self.assertIn('onboarding-root.md', message)
        self.assertEqual(message.count((self.install / 'prompts/user-rules.md').read_text().strip()), 1)
        self.assertEqual(self.call('ltc-db', 'project', 'show', 'LetThemCook')['chef_harness'], 'codex')

    def test_choose_among_matching_local_spaces(self):
        local = {'id': 'one', 'folder': str(self.install), 'name': 'Kitchen one', 'tabs': []}
        remote = dict(local, id='remote', machine='vps')
        self.desktop.write_text(json.dumps([remote, local, dict(local, id='two', name='Kitchen two')]))
        args = ('root', '--harness', 'claude')
        self.onboard(*args, error='Kitchen two')
        self.assertEqual(self.call('ltc-db', 'project', 'list'), [])
        self.onboard(*args, '--space', 'remote', error='no longer available')
        self.assertEqual(self.onboard(*args, '--space', 'two')['space'], 'Kitchen two')
        self.assertEqual([len(s['tabs']) for s in self.spaces()], [0, 0, 1])

    def test_normal_onboarding_reconciles_login_jobs_for_root_and_new_project(self):
        script = r"""
import json
import os
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

path, *args = sys.argv[1:]
sys.path.insert(0, str(Path(path).parent))
sys.argv[:] = [path, *args]
failure = ValueError('fixture GUI domain denied') if os.environ.get('FIXTURE_LOGIN_DENIED') else None
with patch('ltc_login.install', return_value=[{'label': 'fixture'}], side_effect=failure) as install:
    with patch('sys.platform', 'darwin'):
        result = runpy.run_path(path)['main']()
    print(json.dumps({'called': install.call_count, 'result': result}))
"""
        command = [sys.executable, '-c', script, self.install / 'bin/ltc-onboard']
        initial = json.loads(subprocess.check_output([*command, 'root', '--harness', 'codex'],
                                                     env=self.env, cwd=self.install))
        self.assertEqual(initial['called'], 1)
        self.assertEqual(initial['result']['login_recovery'], {'state': 'loaded', 'jobs': [{'label': 'fixture'}]})
        boss = self.bind(self.spaces()[1], 'LetThemCook')
        args = [*command, 'add', '--goal', 'fixture', str(self.project)]
        env = dict(self.env, HC_TERMINAL_ID=boss)
        added = json.loads(subprocess.check_output(args, env=env, cwd=self.install))
        repeated = json.loads(subprocess.check_output(args, env=env, cwd=self.install))
        self.assertEqual([added['called'], repeated['called']], [1, 1])
        self.assertEqual(added['result']['login_recovery'], repeated['result']['login_recovery'])
        blocked = json.loads(subprocess.check_output(args, env=dict(env, FIXTURE_LOGIN_DENIED='1'),
                                                     cwd=self.install))
        self.assertEqual(blocked['result']['login_recovery'],
                         {'state': 'blocked', 'reason': 'fixture GUI domain denied'})
        self.assertEqual(len(self.spaces()), 3)

    def test_add_configures_branch_profile_without_launching_server(self):
        boss = self.boss()
        settings = self.tmp / 'branch-service.json'
        settings.write_text(json.dumps({'argv': ['app', '{port}'], 'port': 23451}))
        args = ('add', '--goal', 'Project with preview', '--branch-service-profile', str(settings),
                '--service-branch', 'review', str(self.project))
        self.git(self.project, 'branch', 'review')
        self.onboard(*args, address=boss)
        self.onboard(*args, address=boss)
        self.assertEqual(self.call('ltc-services', 'status'), {'services': []})
        with sqlite3.connect(self.db.with_name(self.db.name + '.services.sqlite3')) as store:
            project, ref, profile = store.execute('SELECT project,ref,profile FROM branch_profiles').fetchone()
        self.assertEqual((project, ref), (2, 'refs/heads/review'))
        self.assertEqual(json.loads(profile)['port'], 23451)

    def test_preflight_reports_versions_and_missing_dependency_without_registry(self):
        result = self.onboard('preflight', '--harness', 'codex')
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['dependencies']['hc']['version'], 'hc test-version')
        self.assertEqual(result['desktop']['status'], 'reachable')
        self.assertFalse(result['dependencies']['tailscale']['required'])
        self.assertFalse(result['dependencies']['chrome']['required'])
        self.assertEqual(result['project_services']['tailnet'], 'cli_missing')
        (self.tmp / 'commands/claude').unlink()
        blocked = self.onboard('preflight', '--harness', 'claude', WINDOW_CLOSED='1')
        self.assertEqual(blocked['status'], 'blocked')
        self.assertIn('brew install --cask claude-code', blocked['dependencies']['claude']['next'])
        self.assertIn('Open Herdr Desktop', blocked['desktop']['next'])
        self.assertFalse(self.db.exists())
        self.assertEqual(self.spaces(), [self.other])

    def test_legacy_registry_preserves_project_and_task_history(self):
        self.db.parent.mkdir()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript('''CREATE TABLE projects (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE tasks (
                id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
                title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'todo',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);''')
            conn.execute('INSERT INTO projects(id,name,path,description) VALUES (7,?,?,?)',
                         ('Existing app', str(self.project), 'Keep this'))
            conn.execute("INSERT INTO tasks(id,project_id,title,status) VALUES (77,7,'Earlier work','done')")
        boss = self.boss()
        self.onboard('add', '--goal', 'Follow up', str(self.project), address=boss)
        project = self.call('ltc-db', 'project', 'show', 'Existing app')
        self.assertEqual((project['id'], project['description'], project['chef_harness']), (7, 'Keep this', 'codex'))
        task = self.call('ltc-db', 'task', 'show', '77')
        self.assertEqual((task['project'], task['title'], task['status']), ('Existing app', 'Earlier work', 'done'))

    def test_add_reconciles_lost_space_and_chef_responses_without_touching_checkout(self):
        boss = self.boss()
        original = self.git(self.project, 'rev-parse', 'HEAD')
        (self.project / 'draft.txt').write_text('preserve this local work')
        args = ('add', '--harness', 'claude', '--goal', 'Review design', str(self.project))
        self.onboard(*args, address=boss, LOSE_REPLY='space.new', error='Uncertain Space creation')
        self.onboard(*args, address=boss, WINDOW_CLOSED='1', error='Open Herdr Desktop')
        self.onboard(*args, address=boss, LOSE_REPLY='tab.new', error='Uncertain Chef launch')
        result = self.onboard(*args, address=boss)
        self.assertEqual(result['status'], 'awaiting_registration')
        project_space = self.spaces()[2]
        self.assertEqual(len(self.spaces()), 3)
        self.assertEqual(len(project_space['tabs']), 1)
        self.assertEqual(self.call('ltc-db', 'project', 'show', self.project.name)['chef_harness'], 'claude')
        chef = self.bind(project_space, self.project.name)
        self.assertEqual(self.onboard('receive', self.project.name, address=chef), {'goal': 'Review design'})
        self.assertEqual(self.onboard(*args, address=boss)['status'], 'bound')
        self.assertEqual(self.git(self.project, 'rev-parse', 'HEAD'), original)
        self.assertEqual(self.git(self.project, 'status', '--short'), '?? draft.txt')

    def test_absent_results_require_explicit_retry_for_each_external_action(self):
        boss = self.boss()
        args = ('add', '--goal', 'Goal', str(self.project))
        self.onboard(*args, address=boss, FAIL_BEFORE='space.new', error='Uncertain Space creation')
        self.onboard(*args, address=boss, error='--retry-missing space')
        self.assertEqual(len(self.spaces()), 2)
        self.onboard(*args, '--retry-missing', 'space', address=boss, FAIL_BEFORE='tab.new',
                     error='Uncertain Chef launch')
        self.onboard(*args, address=boss, error='--retry-missing chef')
        self.assertEqual(self.spaces()[2]['tabs'], [])
        self.onboard(*args, '--retry-missing', 'chef', address=boss)
        self.assertEqual(len(self.spaces()), 3)
        self.assertEqual(len(self.spaces()[2]['tabs']), 1)

    def test_registration_failure_reuses_the_observed_space(self):
        boss = self.boss()
        args = ('add', '--goal', 'Goal', str(self.project))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TRIGGER test_registration_failure BEFORE INSERT ON projects
                BEGIN SELECT RAISE(ABORT,'simulated registration failure'); END""")
        self.onboard(*args, address=boss, error='simulated registration failure')
        space = self.spaces()[2]
        self.assertEqual(space['tabs'], [])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DROP TRIGGER test_registration_failure')
        self.assertEqual(self.onboard(*args, address=boss)['space_id'], space['id'])
        self.assertEqual(len(self.spaces()), 3)
        self.assertEqual(len(self.spaces()[2]['tabs']), 1)

    def test_boss_mcp_create_requires_boolean_consent_and_forwards_verified_retry(self):
        boss = self.boss()
        listed = self.boss_rpc(boss, 'tools/list')['tools']
        create = next(tool for tool in listed if tool['name'] == 'create_project')
        self.assertIn('confirm_init', create['inputSchema']['required'])
        handoff = self.boss_rpc(boss, 'tools/call', name='receive_handoff')
        self.assertEqual(json.loads(handoff['content'][0]['text'])['question_language'], 'English')
        path = self.tmp / 'New project via Boss'

        def create_via_mcp(address=boss, env=None, **options):
            return self.boss_rpc(address, 'tools/call', env=env, name='create_project', arguments={
                'folder': str(path), 'goal': 'Local project', **options})

        for options in ({}, {'confirm_init': 'true'}, {'confirm_init': False},
                        {'confirm_init': True, 'address': 'unbound'}):
            self.assertTrue(create_via_mcp(**options)['isError'])
        self.assertFalse(path.exists())
        interrupted = create_via_mcp(confirm_init=True, env={'FAIL_BEFORE': 'tab.new'})
        self.assertTrue(interrupted['isError'])
        self.assertIn('Uncertain Chef launch', interrupted['content'][0]['text'])
        self.assertEqual(self.git(path, 'log', '-1', '--format=%s'), 'Initial commit')
        result = create_via_mcp(confirm_init=True)
        self.assertIn('--retry-missing chef', result['content'][0]['text'])
        resumed = create_via_mcp(confirm_init=True, retry_missing='chef')
        self.assertFalse(resumed.get('isError'), resumed)
        self.assertEqual(json.loads(resumed['content'][0]['text'])['status'], 'awaiting_registration')
        self.assertEqual(len(self.spaces()), 3)
        self.assertEqual(len(self.spaces()[2]['tabs']), 1)

    def test_create_requires_consent_and_resumes_initial_commit_failure(self):
        boss = self.boss()
        path = self.tmp / 'Fresh repo'
        args = ('create', '--goal', 'New local project', str(path))
        self.onboard(*args, address=boss, error='--confirm-init')
        self.onboard(*args, '--confirm-init', address='other-terminal', error='does not match')
        self.onboard(*args, '--confirm-init', address=boss, WINDOW_CLOSED='1', error='Open Herdr Desktop')
        self.assertFalse(path.exists())
        self.onboard(*args, '--confirm-init', address=boss, GIT_AUTHOR_NAME='', error='First commit could not be confirmed')
        self.assertTrue((path / '.git').is_dir())
        self.assertEqual(len(self.spaces()), 2)
        self.onboard(*args, address=boss, LOSE_REPLY='space.new', error='Uncertain Space creation')
        first_head = self.git(path, 'rev-parse', 'HEAD')
        self.assertEqual(self.git(path, 'branch', '--show-current'), 'main')
        self.assertEqual(self.git(path, 'remote'), '')
        self.assertEqual(self.git(path, 'ls-tree', '-r', 'HEAD'), '')
        self.onboard(*args, address=boss)
        self.onboard(*args, address=boss)
        self.assertEqual(self.git(path, 'rev-parse', 'HEAD'), first_head)
        self.assertEqual(len(self.spaces()), 3)
        self.assertEqual(len(self.spaces()[2]['tabs']), 1)

    def test_create_refuses_existing_nested_and_replaced_folders(self):
        boss = self.boss()
        link = self.tmp / 'link'
        destination = self.tmp / 'unused'
        link.symlink_to(destination)
        for path, error in [(self.project, 'needs a new folder'),
                            (self.project / 'nested', 'outside any existing Git repository'),
                            (link, 'symbolic link')]:
            self.onboard('create', '--goal', 'Goal', '--confirm-init', str(path), address=boss, error=error)
        path = self.tmp / 'replaced'
        args = ('create', '--goal', 'Goal', '--confirm-init', str(path))
        self.onboard(*args, address=boss, GIT_AUTHOR_NAME='', error='First commit could not be confirmed')
        (path / '.git').rename(path / 'old-git')
        self.git(path, 'init', '-q', '--initial-branch=main', '--template=')
        self.onboard(*args, address=boss, error='repository identity changed')
        path.rename(self.tmp / 'original')
        path.mkdir()
        self.onboard(*args, address=boss, error='Uncertain folder creation')
        self.assertEqual(list(path.iterdir()), [])
        self.assertFalse((self.project / 'nested').exists())
        self.assertFalse(destination.exists())
        self.assertEqual(len(self.spaces()), 2)
