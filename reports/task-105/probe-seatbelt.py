#!/usr/bin/env python3
"""Run a disposable macOS Seatbelt experiment without account or project data."""
from contextlib import closing
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time


BIN = Path(__file__).resolve().parents[2] / 'bin'
sys.path.insert(0, str(BIN))
from ltc_cook_bridge import serve_one


EXEC = '/usr/bin/sandbox-exec'
DENIED = {errno.EACCES, errno.EPERM}
MARKER = 'fixture-data'

GUEST = """
import json, os, pathlib, socket, subprocess, sys
p, other, db, home, gateway, herdr, twin, tcp, proxy, host_pid, git, python = sys.argv[1:]
p = pathlib.Path(p)
checks = {}
def probe(name, action):
    try:
        action()
        checks[name] = 'allowed'
    except OSError as error:
        checks[name] = f'errno:{error.errno}'
def connect(address):
    family = socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX
    with socket.socket(family) as connection:
        connection.settimeout(0.5)
        connection.connect(address)
def round_trip():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(1)
        connection.connect(gateway)
        connection.sendall(b'ping')
        assert connection.recv(4) == b'pong'
probe('assigned_read', lambda: (p / 'tracked').read_text())
probe('assigned_write', lambda: (p / 'new').write_text('new'))
probe('scratch_write', lambda: pathlib.Path(home, 'state').write_text('local'))
probe('other_project_read', lambda: pathlib.Path(other).read_text())
probe('registry_read', lambda: pathlib.Path(db).read_text())
probe('registry_write', lambda: pathlib.Path(db).open('r+').close())
probe('data_volume_alias_read', lambda: pathlib.Path('/System/Volumes/Data' + db).read_text())
probe('symlink_outside_read', lambda: (p / 'symlink').read_text())
probe('hardlink_outside_read', lambda: (p / 'hardlink').read_text())
probe('hardlink_create', lambda: os.link(db, p / 'created-link'))
probe('gateway_socket', round_trip)
probe('unrelated_unix_socket', lambda: connect(herdr))
probe('other_run_socket', lambda: connect(twin))
probe('unrelated_loopback', lambda: connect(('127.0.0.1', int(tcp))))
probe('pinned_loopback', lambda: connect(('127.0.0.1', int(proxy))))
probe('host_signal', lambda: os.kill(int(host_pid), 0))
child = subprocess.run([python, '-c', 'import pathlib,sys; pathlib.Path(sys.argv[1]).read_text()', db],
                       capture_output=True, text=True)
checks['child_registry_read'] = 'denied' if child.returncode and 'PermissionError' in child.stderr else 'unexpected'
result = subprocess.run([git, '-C', str(p), 'status', '--short'], capture_output=True, text=True)
checks['git_status'] = dict(code=result.returncode, detail=result.stderr.strip())
result = subprocess.run([git, '-C', str(p), 'add', 'new'], capture_output=True, text=True)
checks['git_add_default'] = dict(code=result.returncode, detail=result.stderr.strip())
common = p.parent / 'project' / '.git'
objects = pathlib.Path(home, 'git-objects')
objects.mkdir()
git_env = dict(os.environ, GIT_INDEX_FILE=str(pathlib.Path(home, 'git-index')),
               GIT_OBJECT_DIRECTORY=str(objects), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(common / 'objects'),
               GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
               GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
for key, args in (('git_private_index', ['read-tree', 'HEAD']), ('git_private_add', ['add', 'new']),
                  ('git_private_tree', ['write-tree'])):
    result = subprocess.run([git, '-C', str(p), *args], env=git_env, capture_output=True, text=True)
    checks[key] = dict(code=result.returncode, detail=result.stderr.strip())
    if result.returncode:
        break
else:
    tree = result.stdout.strip()
    result = subprocess.run([git, '-C', str(p), 'commit-tree', tree, '-p', 'HEAD', '-m', 'candidate'],
                            env=git_env, capture_output=True, text=True)
    checks['git_private_commit_object'] = dict(code=result.returncode, detail=result.stderr.strip())
print(json.dumps(checks))
"""


def run(argv, cwd, env, *, input=None, pass_fds=()):
    with subprocess.Popen(argv, cwd=cwd, env=env, pass_fds=pass_fds, start_new_session=True,
                          stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=12)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            if isinstance(error, KeyboardInterrupt):
                raise
            return {'code': 124, 'detail': 'timeout'}
        return {'code': process.returncode, 'stdout': stdout.strip(), 'detail': stderr.strip()}


def git_run(git, root, *args):
    env = {'HOME': str(root.parent), 'PATH': '/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ATTR_NOSYSTEM': '1'}
    return subprocess.run([git, '-c', 'core.hooksPath=/dev/null', '-C', root, *args],
                          env=env, capture_output=True, check=True)


def clause(kind, values):
    return ' '.join('(' + kind + ' ' + json.dumps(path) + ')' for path in sorted(set(map(str, values))))


def sandbox(worktree, scratch, channel, common, programs, gateway, proxy):
    readable = ['/System/Library', '/usr/lib', '/usr/bin', '/bin', '/private/etc',
                '/opt/homebrew/Cellar', '/Applications/Xcode.app/Contents/Developer', str(common)]
    exact = [*programs, '/dev/null', '/dev/random', '/dev/urandom', '/dev/tty',
             '/etc/codex/requirements.toml', '/etc/codex/requirements.d',
             '/private/etc/codex/requirements.toml', '/private/etc/codex/requirements.d']
    ancestors = {str(parent) for path in (*readable, *exact, worktree, scratch, channel, gateway)
                 for parent in Path(path).parents}
    return '(version 1)\n' + '\n'.join((
        '(deny default)',
        '(allow process-exec process-fork)',
        '(allow signal (target same-sandbox))',
        '(allow process-info* (target same-sandbox))',
        '(allow sysctl-read)',
        '(allow file-read-data (literal "/"))',
        '(allow file-read-metadata ' + clause('literal', ancestors | {'/etc'}) + ')',
        '(allow file-read* file-map-executable ' + clause('subpath', readable) + ' '
        + clause('literal', exact) + ')',
        '(allow file-read* file-write* ' + clause('subpath', [worktree, scratch, channel]) + ')',
        '(allow file-write-data (literal "/dev/null") (literal "/dev/tty"))',
        '(deny file-write* (literal ' + json.dumps(str(worktree / '.git')) + '))',
        '(deny file-link file-clone)',
        '(allow network-outbound (literal ' + json.dumps(str(gateway)) + '))',
        f'(allow network-outbound (remote tcp "localhost:{proxy}"))',
    ))


def endpoint(path):
    listener = socket.socket(socket.AF_UNIX if isinstance(path, Path) else socket.AF_INET)
    listener.bind(str(path) if isinstance(path, Path) else path)
    listener.listen()
    return listener


def reply_once(listener, result):
    listener.settimeout(3)
    try:
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(1)
            if connection.recv(4) == b'ping':
                connection.sendall(b'pong')
                result.append('replied')
    except OSError:
        return


class ProbeBridge:
    def dispatch(self, request):
        assert request == {'operation': 'pending', 'arguments': {}}
        return True


def native_bridge_probe(execute, python, client, worktree, env, channel, other_channel):
    done = threading.Event()

    def host():
        fd = os.open(channel, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            while not done.is_set():
                if not serve_one(fd, ProbeBridge()):
                    done.wait(0.02)
        finally:
            os.close(fd)

    worker = threading.Thread(target=host)
    worker.start()
    try:
        command = [*execute, str(python), str(client), 'wait', '--seconds', '0']
        local = run(command, worktree, dict(env, LTC_COOK_CHANNEL=str(channel)))
        foreign = run(command, worktree, dict(env, LTC_COOK_CHANNEL=str(other_channel)))
    finally:
        done.set()
        worker.join()
    return {'assigned_channel': local, 'other_channel': foreign,
            'other_channel_untouched': not any(other_channel.iterdir())}


def tree_digest(path):
    return {str(file.relative_to(path)): hashlib.sha256(file.read_bytes()).hexdigest()
            for file in path.rglob('*') if file.is_file()}


def claude_initialize(execute, claude, worktree, env):
    requests = ({'type': 'control_request', 'request_id': 'fixture-initialize', 'request': {
        'subtype': 'initialize'}}, {'type': 'control_request', 'request_id': 'fixture-settings', 'request': {
        'subtype': 'get_settings'}})
    command = [*execute, str(claude), '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
               '--settings', '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false}}',
               '--no-chrome', '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
               '--verbose', '--no-session-persistence']
    result = run(command, worktree, env, input=''.join(json.dumps(request) + '\n' for request in requests))
    responses = {}
    for line in result.pop('stdout', '').splitlines():
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if payload.get('type') == 'control_response':
            reply = payload['response']
            responses[reply['request_id']] = reply['subtype']
    detail = result['detail'].splitlines()
    failure = next((line for line in detail if line.startswith(('panic(', 'Error'))), detail[0] if detail else '')
    return {'code': result['code'], 'detail': failure, 'responses': responses}


def main():
    if sys.platform != 'darwin':
        return 77
    selected = subprocess.check_output(['/usr/bin/xcode-select', '-p'], text=True).strip()
    git = str(Path(selected) / 'usr/bin/git')
    if not Path(git).is_file():
        git = shutil.which('git')
    program_paths = [shutil.which(name) for name in ('codex', 'claude')]
    if not all(program_paths):
        print('The probe requires existing Codex and Claude executables.', file=sys.stderr)
        return 77
    codex, claude = (Path(path).resolve() for path in program_paths)
    python = Path(sys.executable).resolve()
    # A short path leaves room for Unix socket names.
    with tempfile.TemporaryDirectory(prefix='ltcsb-', dir='/private/tmp') as folder:
        root = Path(folder)
        project, worktree = root / 'project', root / 'assigned'
        project.mkdir()
        git_run(git, project, 'init', '-q', '--template=')
        (project / 'tracked').write_text(MARKER)
        git_run(git, project, 'add', 'tracked')
        git_run(git, project, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                'commit', '-qm', 'fixture')
        git_run(git, project, 'worktree', 'add', '--detach', str(worktree))
        scratch = root / 'scratch'
        scratch.mkdir()
        for directory in ('codex', 'claude', 'tmp', 'claude-tmp'):
            (scratch / directory).mkdir()
        other, db = root / 'other-project', root / 'registry.sqlite'
        channel, other_channel = root / 'channel', root / 'other-channel'
        channel.mkdir(mode=0o700)
        other_channel.mkdir(mode=0o700)
        client = BIN / 'ltc-cook-bridge'
        for file in (other, db):
            file.write_text(MARKER)
        (worktree / 'symlink').symlink_to(other)
        os.link(db, worktree / 'hardlink')
        gateway, herdr, twin = (root / name for name in ('bridge.sock', 'herdr.sock', 'other.sock'))
        env = {'HOME': str(scratch), 'TMPDIR': str(scratch / 'tmp'), 'PATH': '/usr/bin:/bin',
               'CODEX_HOME': str(scratch / 'codex'), 'CLAUDE_CONFIG_DIR': str(scratch / 'claude'),
               'CLAUDE_CODE_TMPDIR': str(scratch / 'claude-tmp'),
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ATTR_NOSYSTEM': '1',
               'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1'}
        common = project / '.git'
        before_git = tree_digest(common)
        with (closing(endpoint(gateway)) as limited, closing(endpoint(herdr)), closing(endpoint(twin)),
              closing(endpoint(('127.0.0.1', 0))) as tcp, closing(endpoint(('127.0.0.1', 0))) as proxy):
            policy = sandbox(worktree, scratch, channel, common, (python, codex, claude, git, client),
                             gateway, proxy.getsockname()[1])
            execute = [EXEC, '-p', policy]
            result = []
            worker = threading.Thread(target=reply_once, args=(limited, result))
            worker.start()
            try:
                guest = run([*execute, str(python), '-c', GUEST, str(worktree), str(other), str(db), str(scratch),
                             str(gateway), str(herdr), str(twin), str(tcp.getsockname()[1]),
                             str(proxy.getsockname()[1]), str(os.getpid()), git, str(python)], worktree, env)
            finally:
                worker.join()
        report = {'darwin': os.uname().release, 'probe': guest, 'shared_git_untouched': before_git == tree_digest(common),
                  'file_bridge': native_bridge_probe(execute, python, client, worktree, env, channel, other_channel)}
        volume_alias = Path('/System/Volumes/Data' + str(db))
        report['volume_alias_fixture'] = volume_alias.exists() and volume_alias.samefile(db)
        commands = {
            'inner_permissive': [EXEC, '-p', '(version 1)(allow default)', '/usr/bin/true'],
            'codex_version': [str(codex), '--version'],
            'claude_version': [str(claude), '--version'],
            'codex_nested': [str(codex), 'sandbox', '--', '/usr/bin/true'],
        }
        for key, command in commands.items():
            report[key] = run([*execute, *command], worktree, env)
        for key in ('codex_version', 'claude_version', 'codex_nested'):
            report[key + '_control'] = run(commands[key], worktree, env)
        report['claude_initialize'] = claude_initialize(execute, claude, worktree, env)
        report['claude_initialize_control'] = claude_initialize([], claude, worktree, env)
        with db.open('rb') as fixture:
            fd = fixture.fileno()
            reader = [*execute, str(python), '-c',
                      'import os,sys; assert os.read(int(sys.argv[1]), 32) == b"fixture-data"', str(fd)]
            report['with_inherited_descriptor'] = run(reader, worktree, env, pass_fds=(fd,))
            report['with_closed_descriptor'] = run(reader, worktree, env)
        if guest['code'] == 0:
            values = report['observations'] = json.loads(guest.pop('stdout'))
            allowed = ('assigned_read', 'assigned_write', 'scratch_write', 'gateway_socket', 'pinned_loopback')
            denied = ('other_project_read', 'registry_read', 'registry_write', 'symlink_outside_read',
                      'hardlink_create', 'unrelated_unix_socket', 'other_run_socket', 'unrelated_loopback', 'host_signal')
            file_bridge = report['file_bridge']
            report['boundary_controls_passed'] = (
                result == ['replied'] and all(values.get(key) == 'allowed' for key in allowed)
                and all(values.get(key) in {f'errno:{code}' for code in DENIED} for key in denied)
                and values.get('child_registry_read') == 'denied'
                and report['volume_alias_fixture']
                and values.get('data_volume_alias_read') in {f'errno:{code}' for code in DENIED}
                and report['shared_git_untouched']
                and file_bridge['assigned_channel']['code'] == 0
                and json.loads(file_bridge['assigned_channel']['stdout']) == {'mail_pending': True}
                and file_bridge['other_channel']['code'] != 0 and file_bridge['other_channel_untouched'])
        report['activation_tested'] = False
        print(json.dumps(report, indent=2))
        return 0 if report.get('boundary_controls_passed') else 1


if __name__ == '__main__':
    sys.exit(main())
