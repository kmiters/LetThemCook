"""Probe native Chef restrictions before a new process starts or resumes."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import selectors
import sqlite3
import subprocess
import sys
import time

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from ltc_supervisor import supervisor_role


# Version 2 marks launches that carry the installation-wide user rules.
VERSION = 2
# Version 1 predates shared rules but verified the same launch restrictions.
PRE_USER_RULES_VERSION = 1
CODEX_DISABLED = ('shell_tool', 'unified_exec', 'apps', 'plugins', 'computer_use',
                  'browser_use', 'browser_use_external', 'in_app_browser',
                  'multi_agent', 'multi_agent_v2', 'request_permissions_tool',
                  'code_mode', 'code_mode_only', 'in_app_local_automation',
                  'skill_mcp_dependency_install', 'image_generation', 'remote_control',
                  'memories')
CLAUDE_DENIED = ('Bash', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'Agent', 'Task',
                 'Skill', 'Workflow', 'Computer', 'LSP')
SESSION_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)


def responses(argv, requests, identify, *, timeout=15):
    """Use an isolated native stdio probe. Never print settings or tool credentials."""
    deadline = time.monotonic() + timeout
    buffer = b''
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            for request, key in requests:
                process.stdin.write(json.dumps(request).encode() + b'\n')
                process.stdin.flush()
                if key is None:
                    continue
                while True:
                    if b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        message = json.loads(line)
                        if identify(message) == key:
                            yield message
                            break
                        continue
                    if not selector.select(max(0, deadline - time.monotonic())):
                        raise ValueError('Native policy verification timed out')
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk or len(buffer) + len(chunk) > 4 * 1024 * 1024:
                        raise ValueError('Native policy verification did not return a usable response')
                    buffer += chunk
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def codex_probe(executable, policy_args, root, resume):
    requests = [
        ({'id': 1, 'method': 'initialize',
          'params': {'clientInfo': {'name': 'ltc-chef-policy', 'version': str(VERSION)}}}, 1),
        ({'method': 'initialized'}, None),
        ({'id': 2, 'method': 'config/read', 'params': {'cwd': str(root), 'includeLayers': False}}, 2),
        ({'id': 3, 'method': 'thread/start', 'params': {'cwd': str(root), 'ephemeral': True}}, 3),
    ]
    if resume:
        requests.append(({'id': 4, 'method': 'thread/read', 'params': {'threadId': resume}}, 4))
    replies = {reply['id']: reply.get('result', {}) for reply in responses(
        [executable, *policy_args, 'app-server'], requests, lambda message: message.get('id'))}
    config = replies[2].get('config', {})
    features = config.get('features', {})
    thread = replies[3]
    if (config.get('sandbox_mode') != 'read-only' or config.get('approval_policy') != 'never'
            or (config.get('agents') or {}).get('enabled') is not False
            or any(features.get(feature) is not False for feature in CODEX_DISABLED)
            or thread.get('approvalPolicy') != 'never'
            or thread.get('sandbox') != {'type': 'readOnly', 'networkAccess': False}):
        raise ValueError('Codex effective sandbox, escalation or feature policy does not match the Chef profile')
    if resume:
        verify_history_cwd(replies[4].get('thread', {}).get('cwd'), root)


def verify_history_cwd(cwd, root):
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or Path(cwd).resolve() != root:
        raise ValueError('Migration requires an existing native session from the assigned checkout')


def claude_history(root, resume):
    home = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
    aliases = {str(root), os.getcwd()}
    if sys.platform == 'darwin' and str(root).startswith(('/private/tmp/', '/private/var/')):
        aliases.add(str(root).removeprefix('/private'))
    for cwd in sorted(aliases):
        key = re.sub(r'[^a-zA-Z0-9-]', '-', cwd)
        path = home / 'projects' / key / (resume + '.jsonl')
        if not path.is_file():
            continue
        with path.open('rb') as transcript:
            prefix = transcript.read(256 * 1024)
            for line in prefix.split(b'\n')[:-1]:
                if not line:
                    continue
                entry = json.loads(line)
                if entry.get('sessionId', '').lower() == resume.lower() and 'cwd' in entry:
                    verify_history_cwd(entry['cwd'], root)
                    return
    raise ValueError('Migration requires a Claude session from the assigned checkout')


def claude_probe(executable, policy_args):
    requests = [({'type': 'control_request', 'request_id': subtype,
                  'request': {'subtype': subtype}}, subtype)
                for subtype in ('initialize', 'get_settings', 'mcp_status')]
    replies = {reply['response']['request_id']: reply['response'].get('response', {}) for reply in responses(
        [executable, *policy_args, '-p', '--input-format', 'stream-json', '--output-format',
         'stream-json', '--verbose', '--no-session-persistence'],
        requests, lambda message: message.get('response', {}).get('request_id'))}
    effective = replies['get_settings'].get('effective', {})
    servers = replies['mcp_status'].get('mcpServers', [])
    if (replies['initialize'].get('current_permission_mode') != 'dontAsk'
            or effective.get('disableClaudeAiConnectors') is not True
            or not set(CLAUDE_DENIED).issubset((effective.get('permissions') or {}).get('deny', []))
            or [(s.get('name'), s.get('status')) for s in servers] != [('ltc_chef', 'connected')]):
        raise ValueError('Claude effective permissions or exclusive Chef MCP connection could not be verified')


def terminal_birth(address, root, *, get_terminal=None):
    if get_terminal is None:
        data = json.loads(subprocess.check_output(['hc', 'get', address], stderr=subprocess.DEVNULL, timeout=5))
    else:
        data = get_terminal(os.environ.get('HC_SESSION') or 'default', address)
    if (not isinstance(data, dict) or data.get('address') != address or data.get('state') != 'live'
            or not isinstance(data.get('cwd'), str) or Path(data['cwd']).resolve() != root
            or type(data.get('created_ms')) is not int):
        raise ValueError('Cannot verify the live Chef terminal')
    return data['created_ms']


def record(db, project, root, space, harness, resume):
    terminal = os.environ.get('HC_TERMINAL_ID')
    if not terminal or os.environ.get('HC_SOCKET'):
        raise ValueError('Chef preflight requires its assigned Herdr terminal')
    session = os.environ.get('HC_SESSION') or 'default'
    birth = terminal_birth(terminal, root)
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn, conn:
        row = conn.execute('SELECT path, space, chef_harness FROM projects WHERE id=?', (project,)).fetchone()
        if not row or Path(row[0]).resolve() != root or row[1:] != (space, harness):
            raise ValueError('Chef project registration changed before launch')
        conn.execute('''CREATE TABLE IF NOT EXISTS chef_policy_receipts (
            project_id INTEGER NOT NULL, space TEXT NOT NULL, hc_session TEXT NOT NULL,
            terminal TEXT NOT NULL, created_ms INTEGER NOT NULL, root TEXT NOT NULL, harness TEXT NOT NULL, version INTEGER NOT NULL,
            resumed_session TEXT, PRIMARY KEY (project_id, space, hc_session, terminal))''')
        conn.execute('INSERT OR REPLACE INTO chef_policy_receipts VALUES (?,?,?,?,?,?,?,?,?)',
                     (project, space, session, terminal, birth, str(root), harness, VERSION, resume or None))


def tab_verified(db, project, tab, *, get_terminal=None):
    terminals = tab.get('terminals', [])
    if len(terminals) != 1 or os.environ.get('HC_SOCKET'):
        return False
    address = terminals[0].get('terminal')
    root = Path(project['path']).resolve()
    if not isinstance(address, str) or not address:
        return False
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chef_policy_receipts'").fetchone():
            return False
        receipt = conn.execute('''SELECT created_ms FROM chef_policy_receipts
            WHERE project_id=? AND space=? AND hc_session=? AND terminal=?
            AND root=? AND harness=? AND version=?''',
                                 (project['id'], project['space'], os.environ.get('HC_SESSION') or 'default',
                                  address, str(root), project['chef_harness'], VERSION)).fetchone()
    if not receipt:
        return False
    try:
        return terminal_birth(address, root, get_terminal=get_terminal) == receipt[0]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False


def guarded_launch(harness, executable, metadata, policy_args, cli_args):
    database, project, checkout, space, resume = metadata
    root = Path(checkout).resolve(strict=True)
    if Path.cwd().resolve() != root or (resume and not SESSION_ID.fullmatch(resume)):
        raise ValueError('Chef checkout or native session ID is invalid')
    if harness == 'codex':
        codex_probe(executable, policy_args, root, resume)
    else:
        if resume:
            claude_history(root, resume)
        claude_probe(executable, policy_args)
    record(Path(database).resolve(strict=True), int(project), root, space, harness, resume)
    print(f'{supervisor_role(root)} policy verified ({harness}, {"resume" if resume else "startup"}). '
          'Use project reads, registered Cook dispatch and approved verify_test profiles. '
          'Operator shell and host permissions still apply.', file=sys.stderr, flush=True)
    os.execv(executable, [executable, *cli_args])


if __name__ == '__main__':
    try:
        executable, *metadata, marker = sys.argv[1:8]
        if marker != '--':
            raise ValueError('Missing policy arguments')
        argv = sys.argv[8:]
        policy_end = next(i for i, arg in enumerate(argv) if arg in ('--resume', '-p', '--'))
        guarded_launch('claude', executable, metadata, argv[:policy_end], argv)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration,
            sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f'{supervisor_role(Path.cwd())} startup blocked before Claude launch: {error}')
