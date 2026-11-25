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

from chef_fixture import bind_chef, CHEF_GET


BIN = Path(__file__).resolve().parents[1] / 'bin'


class ChefToolsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.db = self.root / 'registry.sqlite'
        self.tools = self.root / 'bin'
        self.tools.mkdir()
        for name in ('git', 'bash', 'dirname'):
            (self.tools / name).symlink_to(shutil.which(name))
        (self.tools / 'python3').symlink_to(sys.executable)
        self.env = dict(os.environ, HOME=str(self.root), PATH=str(self.tools), LTC_DB=str(self.db),
                        HC_SESSION='isolated', HC_TERMINAL_ID='chef')
        self.env.pop('HC_SOCKET', None)
        self.env.pop('CODEX_HOME', None)
        self.script('hc', 'import os, sys, subprocess, json\n' + CHEF_GET + """
assert sys.argv[1] == 'run'
child = sys.argv[sys.argv.index('--') + 1:]
if len(child) > 1 and child[1].endswith('ltc_passive_start.py'):
    child = child[6:]
subprocess.run(child, cwd=sys.argv[sys.argv.index('--cwd') + 1], check=True)
print(json.dumps({'address': 'test-cook'}))
""")
        self.script('codex', """import sys
from pathlib import Path
assert '--approve-for-me' in sys.argv
assert '--sandbox' not in sys.argv
Path('app.py').write_text('Cook change')
""")
        for command in (['git', 'init', '-q'], ['git', 'add', 'app.py'],
                        ['git', '-c', 'user.name=Test', '-c', 'user.email=test@invalid',
                         'commit', '-qm', 'base']):
            if command[1] == 'add':
                (self.project / 'app.py').write_text('base')
            subprocess.run(command, cwd=self.project, env=self.env, check=True)
        self.registry('project', 'add', 'test', str(self.project), '--space', 'space')
        bind_chef(self.env, 'space')
        self.server = [sys.executable, '-I', '-B', str(BIN / 'ltc_chef_tools.py'),
                       'codex', str(self.db), 'test', str(self.project)]

    def script(self, name, body):
        path = self.tools / name
        path.write_text('#!' + sys.executable + '\n' + body)
        path.chmod(0o755)

    def registry(self, *args):
        return json.loads(subprocess.check_output([BIN / 'ltc-db', *args], env=self.env, text=True))

    def rpc(self, method, **params):
        request = dict(jsonrpc='2.0', id=1, method=method, params=params)
        result = subprocess.run(self.server, input=json.dumps(request) + '\n', env=self.env,
                                text=True, capture_output=True, check=True, timeout=15)
        return json.loads(result.stdout)['result']

    def call(self, tool, **fields):
        return self.rpc('tools/call', name=tool, arguments=fields)

    def success(self, tool, **fields):
        result = self.call(tool, **fields)
        self.assertFalse(result.get('isError'), result)
        return result['content'][0]['text']

    def test_registered_dispatch_writes_only_in_cook_worktree(self):
        self.assertIn('tools', self.rpc('initialize', protocolVersion='2025-11-25')['capabilities'])
        self.assertIn('dispatch', [t['name'] for t in self.rpc('tools/list')['tools']])
        original = self.project / 'app.py'
        original.write_text('unsaved user work')
        self.assertIn('unsaved user work', self.success('diff'))
        self.assertEqual(self.success('read_path', path='app.py'), 'unsaved user work')
        title = '--config=untouched $(literal)'
        task = json.loads(self.success('task_add', title=title, intent='update', checks='review changes'))
        self.assertEqual(task['title'], title)
        self.success('task_update', task_id=task['id'], status='in_progress')
        self.success('status')
        run = json.loads(self.success('dispatch', task_id=task['id'], role='developer', routing_reason='small_checked'))
        self.assertEqual(run['profile'], 'simple')
        self.assertEqual((Path(run['worktree']) / 'app.py').read_text(), 'Cook change')
        self.assertIn('+Cook change', self.success('diff', run_id=run['run_id']))
        self.assertEqual(original.read_text(), 'unsaved user work')

    def test_metrics_is_bound_to_assigned_project(self):
        other = self.root / 'other'
        other.mkdir()
        subprocess.run(['git', 'init', '-q', str(other)], env=self.env, check=True)
        self.registry('project', 'add', 'other', str(other), '--space', 'other-space')
        self.registry('task', 'add', 'other', 'Private task')
        result = json.loads(self.success('metrics'))
        self.assertEqual(result['project'], 'test')
        self.assertEqual(result['task_count'], 0)
        self.assertTrue(self.call('metrics', project='other').get('isError'))

    def test_forbidden_tools_fields_paths_and_cross_project_ids(self):
        original = self.project / 'app.py'
        (self.project / 'outside').symlink_to(self.root)
        other = self.root / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], env=self.env, check=True)
        self.registry('project', 'add', 'other', str(other), '--space', 'elsewhere')
        task = self.registry('task', 'add', 'other', 'untouched')
        for tool, fields in [
            ('Write', {'path': 'app.py', 'content': 'changed'}), ('apply_patch', {}),
            ('Bash', {'command': 'touch app.py'}), ('read_path', {'path': '../registry.sqlite'}),
            ('read_path', {'path': 'outside/registry.sqlite'}), ('diff', {'directory': '/'}),
            ('diff', {'member': 'elsewhere'}), ('dispatch', {'task_id': 1, 'config': '/tmp/other'}),
            ('task_add', {'title': 'fake', 'db': str(original)}), ('send', {'run_id': True, 'message': 'x'}),
            ('task_update', {'task_id': task['id'], 'title': 'changed'}),
            ('dispatch', {'task_id': task['id']}), ('resume', {'run_id': 999}),
            ('onboard_project', {'folder': str(other), 'goal': 'other project'}),
            ('create_project', {'folder': str(self.root / 'new'), 'goal': 'new project', 'confirm_init': True}),
        ]:
            with self.subTest(tool=tool, fields=fields):
                self.assertTrue(self.call(tool, **fields)['isError'])
        self.assertEqual(original.read_text(), 'base')
        self.assertEqual(self.registry('task', 'show', str(task['id']))['title'], 'untouched')
        self.assertFalse((other / '.letthemcook').exists())
        self.assertFalse((self.root / 'new').exists())
        names = {tool['name'] for tool in self.rpc('tools/list')['tools']}
        self.assertTrue({'onboard_project', 'create_project'}.isdisjoint(names))
        self.env['HC_SOCKET'] = 'unexpected'
        self.assertTrue(self.call('task_add', title='x')['isError'])
        self.env.pop('HC_SOCKET')
        self.env['HC_TERMINAL_ID'] = 'unbound'
        self.assertTrue(self.call('task_add', title='x')['isError'])
        self.assertEqual(len(self.registry('task', 'list')), 1)

    def copy_installation(self):
        installation = self.root / 'installation/bin'
        shutil.copytree(BIN, installation, ignore=shutil.ignore_patterns('__pycache__'))
        self.server[3] = str(installation / 'ltc_chef_tools.py')
        return installation

    def test_whatsup_returns_one_complete_report_and_dashboard_link(self):
        installation = self.copy_installation()
        report = ''.join(f'- #{i} [task](http://example.invalid/{i}) (unverified)\n' for i in range(1600))
        report += '[Project kanban](http://127.0.0.1:30001/projects/1)\n[Dashboard](http://127.0.0.1:30169/)\n'
        fixture = self.root / 'report.md'
        fixture.write_text(report)
        calls = self.root / 'calls'
        (installation / 'ltc-whatsup').write_text('#!' + sys.executable + '\n' + f"""
import os, sys
from pathlib import Path
assert os.environ['LTC_DB'] == {str(self.db)!r}
assert sys.argv[1:] == ['--summarize', 'claude', '--language=Polish', '--', 'test']
with Path({str(calls)!r}).open('a') as handle:
    handle.write('call\\n')
print(Path({str(fixture)!r}).read_text(), end='')
""")
        self.server[4] = 'claude'
        with subprocess.Popen(self.server, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=self.env) as server:
            try:
                def request(**fields):
                    req = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name='whatsup', arguments=fields))
                    server.stdin.write(json.dumps(req) + '\n')
                    server.stdin.flush()
                    result = json.loads(server.stdout.readline())['result']
                    self.assertFalse(result.get('isError'), result)
                    return json.loads(result['content'][0]['text'])

                page = request(language='Polish')
                pieces = [page['markdown']]
                while page['next_cursor']:
                    cursor = page['next_cursor']
                    page = request(cursor=cursor)
                    self.assertEqual(request(cursor=cursor), page)
                    pieces.append(page['markdown'])
                self.assertEqual(''.join(pieces), report)
            finally:
                server.stdin.close()
        self.assertEqual(calls.read_text(), 'call\n')
        (installation / 'ltc-usage').write_text('#!' + sys.executable +
            '\nimport sys\nassert len(sys.argv) == 1\nprint("http://127.0.0.1:30169/")\n')
        self.assertEqual(self.success('token_usage').strip(), 'http://127.0.0.1:30169/')
        for tool, fields in (('whatsup', {'project': 'other'}), ('whatsup', {'db': 'other'}),
                             ('whatsup', {'harness': 'sh'}), ('whatsup', {'cursor': 'stale'}),
                             ('token_usage', {'port': 8090})):
            self.assertTrue(self.call(tool, **fields)['isError'])

    def test_scoped_cleanup_status_and_normal_cleanup_only(self):
        self.registry('task', 'add', 'test', 'own')
        run = json.loads(self.success('dispatch', task_id=1))
        installation = self.copy_installation()
        (installation / 'ltc-cook-control').write_text('#!' + sys.executable +
            '\nimport sys\nassert sys.argv[1:] == ["cleanup", "--help"]\nsys.exit(2)\n')
        blocked = self.call('close', run_id=run['run_id'])
        self.assertIn('separate close and cleanup', blocked['content'][0]['text'])
        self.assertTrue(blocked['isError'])
        self.assertTrue(Path(run['worktree']).exists())

        other = self.root / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], env=self.env, check=True)
        self.registry('project', 'add', 'other', str(other), '--space', 'other-space')
        self.registry('task', 'add', 'other', 'foreign data')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""INSERT INTO cook_runs(id,task_id,project_id,space,worktree,base,hc_session,name,profile,launch_state)
                VALUES (99,2,2,'other-space','foreign-private','base','isolated','other','default','started')""")
            conn.executescript("""
                CREATE TABLE cleanup_items(batch_id,run_id,result);
                CREATE TABLE IF NOT EXISTS cook_reports(id INTEGER PRIMARY KEY,run_id,outcome,validation,review_url,created_at);
                CREATE TABLE cleanup_reports(report_id);
                INSERT INTO cleanup_reports VALUES (7),(88);
                INSERT INTO cook_reports(id,run_id,outcome,validation,review_url,created_at) VALUES (7,1,'own','reason','',''),(88,99,'foreign-private','foreign-private','','');
                INSERT INTO cleanup_items VALUES (3,1,'{"state":"refused"}'),(3,99,'{"state":"foreign-private"}');
            """)
        status = dict(schedule=dict(state='installed', execution='recent', reason='foreign-private'),
                      worker='idle', last_batch=dict(id=3, state='failed', error='foreign-private',
                                                     results=[dict(run_id=99, reason='foreign-private')]))
        (installation / 'ltc-cleanup').write_text('#!' + sys.executable + '\nimport sys\n' +
            f"assert sys.argv[1:] == ['--db', {str(self.db)!r}, 'status']\nprint({json.dumps(status)!r})\n")
        (installation / 'ltc-cleanup').chmod(0o755)
        output = self.success('cleanup_status')
        self.assertNotIn('foreign-private', output)
        projection = json.loads(output)
        self.assertEqual(projection['shared_scheduler']['execution'], 'recent')
        self.assertEqual(projection['project_items'], [dict(run_id=1, task_id=1, state='refused')])
        self.assertEqual(projection['recent_refusals'], [dict(run_id=1, task_id=1, report_id=7)])
        calls = self.root / 'cleanup-calls'
        refusal = dict(run_id=1, task_id=1, worktree=run['worktree'], state='refused',
                       reason='worktree too recent', report_id=7)
        (installation / 'ltc-cook-control').write_text('#!' + sys.executable + '\n' + f"""
from pathlib import Path
import sys
if sys.argv[1:] == ['cleanup', '--help']:
    sys.exit(0)
with Path({str(calls)!r}).open('a') as handle:
    handle.write(str(sys.argv[1:]) + '\\n')
if sys.argv[1:] == ['finalization-status', '--', '1']:
    print('{{"run_id":99,"task_id":2,"worktree":"foreign-private","state":"blocked"}}')
    sys.exit(1)
assert sys.argv[1:] == ['cleanup', '--', '1']
print({json.dumps(refusal)!r})
sys.exit(1)
""")
        for tool, fields in (('cleanup', {'run_id': 99}), ('close', {'run_id': 99}),
                             ('cook_finalization_status', {'run_id': 99}),
                             ('cook_finalize', {'run_id': 99, 'source_commit': 'a' * 40, 'target_after': 'a' * 40}),
                             ('cook_finalize', {'run_id': 1, 'discard_changes': True}),
                             ('close', {'run_id': 1, 'discard_changes': True}),
                             ('cleanup', {'run_id': 1, 'discard_changes': True}),
                             ('cleanup_status', {'project': 'other'}), ('cleanup', {'scheduled': True})):
            self.assertTrue(self.call(tool, **fields)['isError'])
        self.assertFalse(calls.exists())
        rejected = self.call('cleanup', run_id=1)
        self.assertTrue(rejected['isError'])
        self.assertEqual(json.loads(rejected['content'][0]['text']), refusal)
        foreign = self.call('cook_finalization_status', run_id=1)
        self.assertTrue(foreign['isError'])
        self.assertIn('Unverified cleanup response', foreign['content'][0]['text'])
        self.assertNotIn('foreign-private', foreign['content'][0]['text'])
        self.assertEqual(calls.read_text(), "['cleanup', '--', '1']\n['finalization-status', '--', '1']\n")
        self.assertTrue(Path(run['worktree']).exists())

    def test_attempt_reconciliation_is_scoped_and_checks_receipt(self):
        self.registry('task', 'add', 'test', 'own')
        run = json.loads(self.success('dispatch', task_id=1))
        installation = self.copy_installation()
        receipt = self.root / 'attempt-receipt'
        receipt.write_text(json.dumps(dict(run_id=1, task_id=1, worktree=run['worktree'],
                                           state='reconciled', attempts=1)))
        tool = installation / 'ltc-cook-control'
        tool.write_text('#!' + sys.executable + '\n' + f'''
import sys
from pathlib import Path
if sys.argv[1:] == ['cleanup', '--help']: sys.exit(0)
assert sys.argv[1:] in (['close-attempts', '--', '1'], ['cancel-intent', '--operation=close', '--', '1'])
print(Path({str(receipt)!r}).read_text())
''')
        tool.chmod(0o755)
        status = installation / 'ltc-status'
        status.write_text('#!' + sys.executable + "\nimport sys\nassert sys.argv[1:] == ['--pending-close','--','test']\nprint('{}')\n")
        status.chmod(0o755)
        self.assertEqual(json.loads(self.success('status', pending_close=True)), {})
        self.assertEqual(json.loads(self.success('close_attempts', run_id=1))['attempts'], 1)
        self.assertTrue(self.call('close_attempts', run_id=99)['isError'])
        receipt.write_text(json.dumps(dict(run_id=1, task_id=1, worktree='foreign', state='reconciled', attempts=1)))
        self.assertIn('Unverified cleanup response', self.call('close_attempts', run_id=1)['content'][0]['text'])
        receipt.write_text(json.dumps(dict(run_id=1, task_id=1, worktree=run['worktree'], state='reconciled', attempts=-1)))
        self.assertIn('Unexpected terminal attempt', self.call('close_attempts', run_id=1)['content'][0]['text'])
        receipt.write_text(json.dumps(dict(run_id=1, task_id=1, worktree=run['worktree'], state='intent_cancelled', operation='close')))
        self.assertEqual(json.loads(self.success('cancel_intent', run_id=1, operation='close'))['state'], 'intent_cancelled')
        self.assertTrue(self.call('cancel_intent', run_id=1, operation='other')['isError'])
        self.assertTrue(self.call('cancel_intent', run_id=99, operation='close')['isError'])

    def test_codex_preflight_and_configuration_failure(self):
        self.script('codex', """import json, os, sys
from pathlib import Path
if 'list' in sys.argv:
    if any(arg.startswith('mcp_servers.ltc_chef=') for arg in sys.argv) and 'FINAL' in os.environ:
        print(os.environ['FINAL'])
    else:
        print(os.environ['INVENTORY'])
else:
    Path('launch.json').write_text(json.dumps(sys.argv[1:]))
""")
        launch = [sys.executable, '-I', str(BIN / 'ltc_chef_codex.py'), '--sandbox', 'read-only',
                  '-c', 'mcp_servers.ltc_chef={command="fixture"}']
        env = dict(self.env, INVENTORY='[{"name":"other","enabled":true},{"name":"pending_trust","enabled":true}]',
                   FINAL='[{"name":"ltc_chef","enabled":true},{"name":"other","enabled":false}]')
        local = self.project / '.codex'
        local.mkdir()
        config = local / 'config.toml'
        config.write_text('[mcp_servers.pending_trust]\ncommand="false"\n')
        if sys.version_info < (3, 11):
            self.assertNotEqual(subprocess.run(launch, cwd=self.project, env=env, capture_output=True).returncode, 0)
            config.unlink()
        subprocess.run(launch, cwd=self.project, env=env, check=True)
        argv_file = self.project / 'launch.json'
        args = json.loads(argv_file.read_text())
        self.assertIn('mcp_servers.other.enabled=false', args)
        self.assertIn('mcp_servers.pending_trust.enabled=false', args)
        argv_file.unlink()
        config.write_text('[mcp_servers.pending_trust]\ncommand="false"\n')
        for inventory in ('[]', 'not JSON', '[] trailing', '[{"name":"ltc_chef"}]', '[{}]'):
            result = subprocess.run(launch, cwd=self.project, env=dict(env, INVENTORY=inventory),
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(argv_file.exists())
        result = subprocess.run(launch, cwd=self.project, env=dict(env, FINAL=env['INVENTORY']), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(argv_file.exists())
        config.write_text('not TOML')
        self.assertNotEqual(subprocess.run(launch, cwd=self.project, env=env, capture_output=True).returncode, 0)
        self.assertFalse(argv_file.exists())


if __name__ == '__main__':
    unittest.main()
