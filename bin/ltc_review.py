"""Review a managed Cook submission in a fresh, tool-free model session."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import resource
import shutil
import sqlite3
import subprocess
import tempfile
from uuid import uuid4

from ltc_chef_policy import CODEX_DISABLED
from ltc_cook_control import get_run, is_closed, open_registry, select_checkout
from ltc_endpoint import verify_callback
from ltc_finalization import ancestor, exact_oid, managed_identity, oid
from ltc_harness import toml_value
from ltc_launch import task_lock
from ltc_registry import cleanup_report_condition, format_task, get_brief, has_reports
from ltc_review_records import ensure_attempts, latest_attempt, policy, reviewer_route, submitted_tree
from ltc_worktree import git, verify_managed_tree


ROOT = Path(__file__).resolve().parent.parent
MAX_DIFF = 128 * 1024
MAX_RESPONSE = 64 * 1024
MAX_NATIVE_FILE = 64 * 1024 * 1024
REVIEW_TIMEOUT = 90
SEVERITIES = ('high', 'medium', 'low')
SESSION_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['summary', 'findings', 'verification_limits'],
    'properties': {
        'summary': {'type': 'string'},
        'verification_limits': {'type': 'string'},
        'findings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['severity', 'location', 'detail'],
            'properties': {
                'severity': {'type': 'string', 'enum': list(SEVERITIES)},
                'location': {'type': 'string'},
                'detail': {'type': 'string'},
            },
        }},
    },
}


def verify_source(conn, run, tree):
    if run.get('role', 'generic') not in ('generic', 'designer', 'developer') or is_closed(conn, run['id']):
        raise ValueError('Review requires an open implementation Cook run')
    checkout = select_checkout(conn, run)
    identity = managed_identity(conn, run, checkout)
    worktree = run['worktree']
    verify_managed_tree(checkout, worktree, identity)
    exact_oid(checkout, tree, 'tree')
    exact_oid(checkout, run['base'])
    ancestor(checkout, run['base'], oid(worktree, 'HEAD'),
             'Cook revision does not descend from its registered base')
    entries = git(worktree, 'ls-files', '-v', '-z').stdout.split(b'\0')
    if (any(entry and not entry.startswith(b'H ') for entry in entries)
            or git(worktree, 'diff-index', '--quiet', '--cached', tree, '--', check=False).returncode != 0
            or git(worktree, 'diff-files', '--quiet', '--ignore-submodules=none', '--', check=False).returncode != 0):
        raise ValueError('Cook index or tracked checkout differs from the submitted tree')
    return checkout


def file_limit(size):
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))


def capture_diff(checkout, base, tree):
    command = ['git', '--no-pager', '--no-optional-locks', '--no-replace-objects', '-C', checkout,
               '-c', 'core.fsmonitor=false', 'diff', '--no-ext-diff', '--no-textconv', '--no-color',
               '--no-renames', '--ignore-submodules=none', '--submodule=short', '--patch', base, tree, '--']
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                timeout=20, preexec_fn=lambda: file_limit(MAX_DIFF + 1))
        size = output.tell()
        if size > MAX_DIFF:
            raise ValueError('Git diff exceeds the 128 KiB review limit')
        result.check_returncode()
        output.seek(0)
        return output.read().decode('utf-8', errors='replace')


def response_text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def claude_result(response, session_id):
    if (not isinstance(response, dict) or response.get('session_id') != session_id
            or response.get('type') != 'result' or response.get('subtype') != 'success'
            or response.get('is_error') is not False):
        raise ValueError('Native reviewer did not confirm the requested session and successful result')
    return response.get('structured_output'), session_id


def codex_result(body):
    session = answer = None
    state = 'starting'
    for line in body.splitlines():
        event = json.loads(line)
        kind = event['type']
        if state == 'starting' and kind == 'thread.started':
            session = event['thread_id']
            if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
                raise ValueError('Codex did not confirm a fresh reviewer thread ID')
            state = 'ready'
        elif state == 'ready' and kind == 'turn.started':
            state = 'reviewing'
        elif state == 'reviewing' and kind in ('item.started', 'item.updated', 'item.completed'):
            item = event['item']
            if item['type'] not in ('reasoning', 'agent_message'):
                raise ValueError('Codex reviewer returned an unexpected tool or item')
            if item['type'] == 'agent_message' and kind == 'item.completed':
                if answer is not None:
                    raise ValueError('Codex reviewer returned multiple answers')
                answer = json.loads(item['text'])
        elif state == 'reviewing' and kind == 'turn.completed':
            state = 'completed'
        else:
            raise ValueError('Codex reviewer did not confirm one successful turn')
    if state != 'completed':
        raise ValueError('Codex reviewer did not complete its turn')
    return answer, session


def validate_result(result):
    if (not isinstance(result, dict) or result.keys() != set(SCHEMA['required'])
            or not response_text(result['summary'], 2000) or not response_text(result['verification_limits'], 2000)
            or not isinstance(result['findings'], list) or len(result['findings']) > 12):
        raise ValueError('Native reviewer returned an invalid review')
    for finding in result['findings']:
        if (not isinstance(finding, dict) or finding.keys() != {'severity', 'location', 'detail'}
                or finding['severity'] not in SEVERITIES or not response_text(finding['location'], 500)
                or not response_text(finding['detail'], 2000)):
            raise ValueError('Native reviewer returned an invalid finding')
    return result


def claude_command(executable, route, session_id, instructions):
    command = [executable, '--print', '--restricted', '--tools', '',
               '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--disable-slash-commands',
               '--setting-sources', '', '--settings', json.dumps({
                   'disableAllHooks': True, 'disableClaudeAiConnectors': True, 'fallbackModel': [],
               }), '--permission-mode', 'dontAsk', '--no-session-persistence', '--session-id', session_id,
               '--max-turns', '1',
               '--output-format', 'json', '--json-schema', json.dumps(SCHEMA),
               '--system-prompt', instructions]
    if route.model:
        command.extend(('--model', route.model))
    if route.reasoning_effort:
        command.extend(('--effort', route.reasoning_effort))
    return command


def codex_command(executable, route, instructions, scratch):
    schema = Path(scratch) / 'review-schema.json'
    schema.write_text(json.dumps(SCHEMA), encoding='utf-8')
    command = [executable, '--no-daemon', '--ask-for-approval', 'never',
               '-c', 'web_search="disabled"', '-c', 'mcp_servers={}', '-c', 'agents.enabled=false',
               '-c', 'developer_instructions=' + toml_value(instructions)]
    for feature in (*CODEX_DISABLED, 'hooks', 'skill_search', 'apply_patch_freeform'):
        command.extend(('--disable', feature))
    command.extend(['exec', '--sandbox', 'read-only', '--ignore-user-config', '--ignore-rules',
                    '--ephemeral', '--skip-git-repo-check', '--json', '--output-schema', str(schema)])
    if route.model:
        command.extend(('--model', route.model))
    if route.reasoning_effort:
        command.extend(('-c', 'model_reasoning_effort=' + toml_value(route.reasoning_effort)))
    return [*command, '-']


def request_review(route, session_id, instructions, evidence, lock_fd):
    executable = shutil.which(route.harness)
    if not executable:
        raise ValueError(f'{route.harness} reviewer executable was not found')
    executable = os.path.abspath(executable)
    # Keep native authentication and provider configuration. Drop inherited LTC/Herdr identity,
    # nested-session overrides and all other agent or project environment.
    names = {'PATH', 'HOME', 'LANG', 'LC_ALL', 'USER', 'LOGNAME',
             'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'SSL_CERT_FILE', 'NODE_EXTRA_CA_CERTS'}
    if route.harness == 'claude':
        names.update({'CLAUDE_CONFIG_DIR', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                      'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_OAUTH_TOKEN'})
    else:
        names.update({'CODEX_HOME', 'CODEX_API_KEY', 'OPENAI_API_KEY', 'OPENAI_BASE_URL'})
    env = {key: value for key, value in os.environ.items() if key in names}
    env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', ENABLE_TOOL_SEARCH='false',
               CLAUDE_CODE_DISABLE_CLAUDE_MDS='1', API_TIMEOUT_MS='65000')
    with tempfile.TemporaryDirectory(prefix='ltc-cook-review-') as scratch, tempfile.TemporaryFile() as output:
        env['TMPDIR'] = scratch
        if route.harness == 'claude':
            command = claude_command(executable, route, session_id, instructions)
        else:
            env['CODEX_SQLITE_HOME'] = scratch
            command = codex_command(executable, route, instructions, scratch)
        completed = subprocess.run(command, cwd=scratch, env=env, input=evidence, text=True, encoding='utf-8',
                                   stdout=output, stderr=subprocess.DEVNULL, timeout=REVIEW_TIMEOUT,
                                   pass_fds=(lock_fd,), preexec_fn=lambda: file_limit(MAX_NATIVE_FILE))
        completed.check_returncode()
        output.seek(0)
        body = output.read(MAX_RESPONSE + 1)
    if len(body) > MAX_RESPONSE:
        raise ValueError('Native reviewer response exceeds the output limit')
    if route.harness == 'claude':
        result, native_session = claude_result(json.loads(body), session_id)
    else:
        result, native_session = codex_result(body)
    return validate_result(result), native_session


def scoped_report(conn, project, report_id):
    row = conn.execute('SELECT id FROM projects WHERE name=?', (project,)).fetchone()
    if not row:
        raise ValueError('Project is unavailable')
    project_id = row['id']
    verify_callback(conn, project_id, os.environ.get('HC_TERMINAL_ID'))
    report = conn.execute(f"""SELECT item.*,t.title,t.description FROM cook_reports item
        JOIN cook_runs r ON r.id=item.run_id JOIN projects p ON p.id=r.project_id
        JOIN tasks t ON t.id=r.task_id AND t.project_id=p.id
        WHERE item.id=? AND p.id=? AND r.space=p.space AND NOT ({cleanup_report_condition(conn)})""",
                          (report_id, project_id)).fetchone() if has_reports(conn) else None
    if not report:
        raise ValueError('Cook report is outside the assigned project and Space')
    run = get_run(conn, report['run_id'])
    return run, dict(report), policy(conn, project_id)


def view(run, report, settings, tree, attempt):
    result = {'role': 'reviewer', 'harness': attempt['harness'] if attempt else settings['harness'], 'mode': settings['mode'],
              'task_id': run['task_id'], 'run_id': run['id'], 'report_id': report['id'],
              'base': run['base'], 'source_tree': tree, 'attempt': attempt}
    if attempt:
        return dict(result, state=attempt['state'])
    state = 'off' if settings['mode'] == 'off' else 'pending' if tree else 'snapshot_missing'
    return dict(result, state=state)


def finish_attempt(conn, attempt, *, result=None, reason=None, native_session=None):
    with conn:
        conn.execute("""UPDATE cook_review_attempts SET state=?, reason=?, result=?, native_session_id=?,
            finished_at=CURRENT_TIMESTAMP WHERE id=? AND state='running'""",
                     ('completed' if result is not None else 'failed', reason,
                      json.dumps(result) if result is not None else None, native_session, attempt))


def evidence_payload(conn, run, report, tree, diff):
    task = {'id': run['task_id'], 'title': report['title'], 'description': report['description'],
            'brief': get_brief(conn, run['task_id'])}
    brief = format_task(task)
    return json.dumps({'task': brief[:16000], 'task_excerpt_truncated': len(brief) > 16000,
                       'base': run['base'], 'source_tree': tree,
                       'cook_outcome': report['outcome'], 'cook_validation': report['validation'],
                       'diff': diff}, ensure_ascii=False)


def review(db, project, report_id, *, status=False, retry=False):
    with closing(open_registry(db)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        run, report, settings = scoped_report(conn, project, report_id)
        tree = submitted_tree(conn, report_id)
        attempt = latest_attempt(conn, report_id)
        if not attempt and (settings['mode'] == 'off' or not tree):
            return view(run, report, settings, tree, None)
        if attempt and attempt['state'] == 'completed' and (status or settings['mode'] == 'off'):
            return view(run, report, settings, tree, attempt)
        with task_lock(db, run['task_id']) as fd:
            if fd is None:
                if attempt and attempt['state'] == 'running':
                    return view(run, report, settings, tree, attempt)
                return dict(view(run, report, settings, tree, attempt), state='busy')
            run, report, settings = scoped_report(conn, project, report_id)
            attempt = latest_attempt(conn, report_id)
            if attempt and attempt['state'] == 'running':
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    ensure_attempts(conn)
                finish_attempt(conn, attempt['id'], reason='Previous review process was interrupted')
                attempt = latest_attempt(conn, report_id)
            if status or settings['mode'] == 'off':
                return view(run, report, settings, tree, attempt)
            if attempt and attempt['state'] == 'completed':
                saved = view(run, report, settings, tree, attempt)
                try:
                    verify_source(conn, run, tree)
                except (ValueError, OSError, subprocess.SubprocessError):
                    return dict(saved, state='stale', reason='Submitted tree is no longer the verified Cook result')
                return saved
            if attempt and not retry:
                return view(run, report, settings, tree, attempt)

            with conn:
                conn.execute('BEGIN IMMEDIATE')
                ensure_attempts(conn)
                session = str(uuid4())
                attempt_id = conn.execute("""INSERT INTO cook_review_attempts
                    (report_id,session_id,profile,base,source_tree,harness,state) VALUES (?,?,?,?,?,?,'running')""",
                    (report_id, session, settings['profile'], run['base'], tree, settings['harness'])).lastrowid
            phase = 'Review configuration'
            try:
                route = reviewer_route(settings['profile'], settings['harness'])
                phase = 'Git snapshot verification'
                checkout = verify_source(conn, run, tree)
                diff = capture_diff(checkout, run['base'], tree)
                instructions = (ROOT / 'prompts/cook-reviewer.md').read_text(encoding='utf-8')
                evidence = evidence_payload(conn, run, report, tree, diff)
                digest = sha256((instructions + '\0' + evidence).encode()).hexdigest()
                with conn:
                    conn.execute("""UPDATE cook_review_attempts SET model=?, reasoning_effort=?, evidence_sha256=?
                        WHERE id=?""", (route.model, route.reasoning_effort, digest, attempt_id))
                phase = 'Native reviewer'
                result, native_session = request_review(route, session, instructions, evidence, fd)
                phase = 'Post-review snapshot verification'
                current, _, _ = scoped_report(conn, project, report_id)
                verify_source(conn, current, tree)
                if any(current[key] != run[key] for key in ('base', 'worktree', 'member_id')):
                    raise ValueError('Cook run identity changed during review')
                finish_attempt(conn, attempt_id, result=result, native_session=native_session)
            except subprocess.TimeoutExpired:
                finish_attempt(conn, attempt_id, reason=f'{phase} timed out')
            except subprocess.CalledProcessError as error:
                finish_attempt(conn, attempt_id, reason=f'{phase} failed (exit {error.returncode})')
            except json.JSONDecodeError:
                finish_attempt(conn, attempt_id, reason='Invalid JSON from reviewer or installation configuration')
            except ValueError as error:
                finish_attempt(conn, attempt_id, reason=str(error)[:500])
            except (OSError, TypeError, KeyError, RecursionError):
                finish_attempt(conn, attempt_id, reason=f'{phase} unavailable')
            return view(run, report, settings, tree, latest_attempt(conn, report_id))
