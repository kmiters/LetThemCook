"""Project provenance from native hooks installed by a verified LTC launch."""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import blake2s
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Optional

from ltc_harness import toml_value

MAX_HOOK = 1024 * 1024
MAX_TAIL = 16 * 1024 * 1024
MAX_LINE = 1024 * 1024
TABLE = 'usage_provenance_v1'
PENDING = 'usage_provenance_pending_v1'
PROVIDERS = {'codex': 'Codex', 'claude': 'Claude Code'}
CLAUDE_TOOL_EVENTS = ('PostToolUse', 'PostToolUseFailure')
EVENTS = {'codex': ('Stop',), 'claude': (*CLAUDE_TOOL_EVENTS, 'Stop')}


def enabled(harness):
    return (harness in PROVIDERS and os.environ.get('LTC_USAGE_PROVENANCE') != '0'
            and find_spec('ltc_usage_attribution') is not None)


def hook_groups(db, harness):
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--db', str(db),
               '--harness', harness]
    events = ('SessionStart', 'SessionEnd', *EVENTS[harness])
    return {event: [{'hooks': [{'type': 'command', 'command': shlex.join(command),
                                'timeout': 3 if event == 'SessionEnd' else 8}]}] for event in events}


def codex_options(groups):
    return [arg for event, rules in groups.items()
            for arg in ('-c', 'hooks.' + event + '=' + toml_value(rules))]


def cook_command(db, harness, argv):
    hooks = hook_groups(db, harness)
    flags = (codex_options(hooks) if harness == 'codex' else
             ['--settings', json.dumps({'hooks': hooks}, separators=(',', ':'))])
    return [argv[0], *flags, *argv[1:]]


def opaque(value):
    if not isinstance(value, str) or not value or len(value) > 512 or '\x00' in value:
        raise ValueError('missing identity')
    return value


def hashed(*values):
    return blake2s(json.dumps(values, separators=(',', ':')).encode(), digest_size=16).digest()


@dataclass(frozen=True)
class Scope:
    project: int
    member: Optional[int]
    root: Path
    launch: bytes
    terminal: bytes
    previous: Optional[str] = None
    expected_session: Optional[str] = None
    native_resume: bool = False


def chef_scope(conn, args, data, herdr_session, event):
    from ltc_endpoint import chef_binding

    labels = data.get('labels') or {}
    root = Path.cwd().resolve()
    project = conn.execute('SELECT id,space FROM projects WHERE path=? AND space=? AND chef_harness=?',
                           (str(root), labels.get('herdr.space'), args.harness)).fetchone()
    if not project:
        raise ValueError('Chef project scope changed')
    project_id, space, address = project['id'], project['space'], data['address']
    token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
    chef_labels = {'ltc.chef.project': str(project_id), 'ltc.chef.registry': token}
    if event == 'SessionStart':
        if any(labels.get(key) not in (None, value) for key, value in chef_labels.items()):
            raise ValueError('unexpected Chef registry')
    elif (chef_binding(conn, project_id) != (address, herdr_session, space, token)
          or any(labels.get(key) != value for key, value in chef_labels.items())):
        raise ValueError('Chef binding changed')
    created = data.get('created_ms')
    if type(created) is not int or created <= 0:
        raise ValueError('missing Chef terminal creation time')
    identity = hashed(herdr_session, address, opaque(data.get('identity')), created)
    return Scope(project_id, None, root, hashed('chef', project_id, identity.hex()), identity)


def terminal(address):
    data = json.loads(subprocess.run(['hc', 'get', address], capture_output=True,
                                     check=True, timeout=2).stdout)
    if data.get('state') != 'live' or data.get('address') != address:
        raise ValueError('terminal is not live')
    return data


def cook_scope(conn, args, data, herdr_session):
    from ltc_launch import current, lookup, matches, verify_scope
    from ltc_worktree import directory_identity, git_dir

    address = data['address']
    delivery = opaque((data.get('labels') or {}).get('ltc.delivery'))
    row = conn.execute('SELECT run_id FROM cook_launches WHERE delivery=?', (delivery,)).fetchone()
    if not row:
        raise ValueError('unknown launch')
    run = dict(conn.execute('SELECT * FROM cook_runs WHERE id=?', (row[0],)).fetchone())
    launch = lookup(conn, run['id'])
    root = Path(run['worktree'])
    if (not launch['terminal_intent_at'] or run['hc_session'] != herdr_session or
            run['harness'] != args.harness or current(conn, run['task_id'])['id'] != run['id']
            or run['terminal'] not in (None, address) or root != Path.cwd().resolve()):
        raise ValueError('Cook launch scope changed')
    verify_scope(conn, run)
    if (directory_identity(root) != json.loads(launch['git_tree'])
            or directory_identity(git_dir(root)) != json.loads(launch['git_admin'])):
        raise ValueError('Cook Git identity changed')
    token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
    if not matches(data, run, launch, token):
        raise ValueError('unexpected Cook terminal')

    previous = conn.execute('''SELECT l.delivery, r.claude_session_id
        FROM cook_runs r LEFT JOIN cook_launches l ON l.run_id=r.id
        WHERE r.id=? AND r.project_id=? AND r.task_id=? AND r.member_id IS ?
        AND r.worktree=? AND r.harness=?''',
                            (run['resumed_from'], run['project_id'], run['task_id'],
                             run['member_id'], run['worktree'], run['harness'])).fetchone()
    expected_session = run['claude_session_id']
    if args.harness == 'claude' and not expected_session:
        raise ValueError('Cook launch has no scoped Claude session')
    return Scope(run['project_id'], run['member_id'], root, hashed('cook', delivery),
                 hashed(herdr_session, address),
                 previous['delivery'] if previous else None, expected_session,
                 bool(previous and expected_session and previous['claude_session_id'] == expected_session))


def ensure_provenance(conn):
    conn.execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
        generation BLOB PRIMARY KEY NOT NULL CHECK(length(generation)=16),
        launch BLOB NOT NULL CHECK(length(launch)=16),
        project_id INTEGER NOT NULL REFERENCES projects(id),
        member_id INTEGER,
        harness TEXT NOT NULL CHECK(harness IN ('Codex', 'Claude Code')),
        terminal BLOB NOT NULL CHECK(length(terminal)=16),
        session BLOB NOT NULL CHECK(length(session)=16),
        predecessor BLOB REFERENCES {TABLE}(generation),
        source TEXT NOT NULL CHECK(source IN ('startup','resume','fork')),
        observed_at REAL NOT NULL,
        active INTEGER NOT NULL CHECK(active IN (0,1)),
        UNIQUE(launch,session)
    )''')
    conn.execute(f'''CREATE UNIQUE INDEX IF NOT EXISTS usage_provenance_v1_active
        ON {TABLE}(launch) WHERE active=1''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS {PENDING} (
        generation BLOB NOT NULL REFERENCES {TABLE}(generation),
        witness BLOB NOT NULL CHECK(length(witness)=16),
        UNIQUE(generation,witness)
    )''')


def start(conn, args, scope, session, event, observed_at):
    launch = scope.launch
    source = event.get('source')
    if source == 'compact':
        return
    prior = conn.execute(f'''SELECT * FROM {TABLE} WHERE launch=?
        ORDER BY rowid DESC LIMIT 1''', (launch,)).fetchone()
    if prior and prior['terminal'] != scope.terminal:
        return
    if prior and prior['active'] and prior['session'] == hashed(session) and prior['source'] == source:
        return  # Duplicate callback for the current generation.
    conn.execute(f'UPDATE {TABLE} SET active=0 WHERE launch=? AND active=1', (launch,))

    predecessor = None
    if source == 'fork' and args.harness == 'codex' and prior:
        try:
            with open_transcript(args.harness, event, session) as stream:
                payload = codex_header(stream, session)
            parent = payload.get('forked_from_id') or payload.get('forked_from_thread_id')
            parent = hashed(opaque(parent))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return
        if parent != prior['session'] or prior['project_id'] != scope.project or prior['member_id'] != scope.member:
            return
        predecessor = prior['generation']
    elif prior or source != ('resume' if scope.native_resume else 'startup'):
        return
    elif scope.previous:
        previous = conn.execute(f'''SELECT generation,session FROM {TABLE}
            WHERE launch=? AND project_id=? AND member_id IS ? AND harness=?
            ORDER BY rowid DESC LIMIT 1''',
                                (hashed('cook', scope.previous), scope.project, scope.member,
                                 PROVIDERS[args.harness])).fetchone()
        if previous and (not scope.native_resume or previous['session'] == hashed(session)):
            predecessor = previous['generation']
    # Native recovery without an evidenced predecessor is intentionally left uncovered.
    if scope.native_resume and predecessor is None:
        return
    generation = hashed(launch.hex(), session)
    conn.execute(f'''INSERT INTO {TABLE}
        (generation,launch,project_id,member_id,harness,terminal,session,predecessor,source,observed_at,active)
        VALUES (?,?,?,?,?,?,?,?,?,?,1) ON CONFLICT(launch,session) DO NOTHING''',
                 (generation, launch, scope.project, scope.member, PROVIDERS[args.harness],
                  scope.terminal, hashed(session), predecessor, source, observed_at))


def open_transcript(harness, event, session):
    if harness == 'codex':
        home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
        roots = (home / 'sessions', home / 'archived_sessions')
    else:
        home = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude').expanduser().resolve()
        roots = (home / 'projects',)
    path = Path(event['transcript_path'])
    if (not path.is_absolute() or not any(path.is_relative_to(root) for root in roots)
            or path.resolve(strict=True) != path):
        raise ValueError('unverified transcript location')
    if harness == 'codex':
        if not path.name.startswith('rollout-') or not path.name.endswith('-' + session + '.jsonl'):
            raise ValueError('unexpected Codex transcript')
    elif path.name != session + '.jsonl' or path.parent.parent != roots[0]:
        raise ValueError('unexpected Claude transcript')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError('transcript must be a regular file')
    return os.fdopen(fd, 'rb')


def codex_header(stream, session):
    line = stream.readline(MAX_LINE + 1)
    if len(line) > MAX_LINE or not line.endswith(b'\n'):
        raise ValueError('incomplete Codex header')
    row = json.loads(line)
    payload = row['payload']
    if row['type'] != 'session_meta' or payload.get('id') != session:
        raise ValueError('unverified Codex thread header')
    return payload


def tail_rows(stream, marker):
    # Bound the work and ignore any incomplete append at the snapshotted EOF.
    size = os.fstat(stream.fileno()).st_size
    offset = max(0, size - MAX_TAIL)
    stream.seek(offset)
    lines = stream.read(size - offset).split(b'\n')
    for line in lines[bool(offset):-1]:
        if marker not in line or len(line) > MAX_LINE:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield row


def responses(harness, event, session, witnesses):
    codex = harness == 'codex'
    matches = {}
    stamps = {}
    with open_transcript(harness, event, session) as stream:
        if codex:
            codex_header(stream, session)
        marker = b'"token_usage_record"' if codex else b'"assistant"'
        for row in tail_rows(stream, marker):
            try:
                if codex:
                    if row.get('type') != 'token_usage_record':
                        continue
                    data = row['payload']
                    if data.get('thread_id') != session:
                        continue
                    response = opaque(data.get('response_id'))
                    if isinstance(data.get('turn_id'), str) and isinstance(data.get('usage'), dict):
                        witness = hashed(data['turn_id'])
                        if witness in witnesses:
                            matches.setdefault(witness, set()).add(response)
                else:
                    if row.get('type') != 'assistant' or row.get('sessionId') != session or row.get('isSidechain'):
                        continue
                    data = row['message']
                    response = opaque(data.get('id'))
                    for block in data.get('content', []):
                        if isinstance(block, dict) and block.get('type') == 'tool_use' and isinstance(block.get('id'), str):
                            witness = hashed(block['id'])
                            if witness in witnesses:
                                matches.setdefault(witness, set()).add(response)
                    if not isinstance(data.get('usage'), dict) or data.get('model') == '<synthetic>':
                        continue
                stamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
                if stamp.tzinfo is None:
                    raise ValueError('missing timezone')
                stamps.setdefault(response, set()).add(stamp)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                # A malformed owned row must never supply a boundary.
                continue
    for witness, candidates in matches.items():
        if not codex and len(candidates) != 1:
            continue
        for response in sorted(candidates):
            times = stamps.get(response, ())
            if len(times) == 1:
                yield witness, response, next(iter(times))


def remember_witness(conn, generation, witness):
    conn.execute(f'''INSERT INTO {PENDING}(generation,witness) VALUES (?,?)
        ON CONFLICT(generation,witness) DO NOTHING''', (generation, hashed(opaque(witness))))
    conn.execute(f'''DELETE FROM {PENDING} WHERE generation=? AND rowid NOT IN
        (SELECT rowid FROM {PENDING} WHERE generation=? ORDER BY rowid DESC LIMIT 256)''',
                 (generation, generation))


def publish(conn, args, scope, generation, event, session):
    from ltc_usage_attribution import record_range

    key = generation['generation']
    witnesses = {row[0] for row in conn.execute(
        f'SELECT witness FROM {PENDING} WHERE generation=?', (key,))}
    if not witnesses:
        return
    try:
        observed = list(responses(args.harness, event, session, witnesses))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return  # The provider may flush the transcript after this hook.
    for witness, response, stamp in observed:
        if stamp.timestamp() < generation['observed_at']:
            continue
        # Source timestamps use datetime's microsecond resolution. Only the named
        # response can match at the lower bound; there is no representable interior.
        end = stamp + timedelta(microseconds=1)
        if end.timestamp() <= stamp.timestamp():
            continue
        identity = key.hex()
        predecessor = generation['predecessor']
        record_range(conn, receipt=hashed(identity, response, stamp.timestamp()).hex(),
                     project_id=scope.project, member_id=scope.member, harness=PROVIDERS[args.harness],
                     session=session, generation=identity, predecessor=predecessor.hex() if predecessor else None,
                     first_response=response, starts_at=stamp.isoformat(), ends_before=end.isoformat())
        conn.execute(f'DELETE FROM {PENDING} WHERE generation=? AND witness=?', (key, witness))


def observe(conn, args, event, observed_at):
    kind = event['hook_event_name']
    allowed = ('SessionStart', 'SessionEnd', *EVENTS[args.harness])
    if kind not in allowed or event.get('agent_id'):
        return
    address = opaque(os.environ.get('HC_TERMINAL_ID'))
    if os.environ.get('HC_SOCKET'):
        return
    herdr_session = os.environ.get('HC_SESSION') or 'default'
    session = opaque(event.get('session_id'))
    live_terminal = terminal(address)
    labels = live_terminal.get('labels')
    if not isinstance(labels, dict):
        return
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        scope = (cook_scope(conn, args, live_terminal, herdr_session)
                 if 'ltc.run' in labels or 'ltc.delivery' in labels
                 else chef_scope(conn, args, live_terminal, herdr_session, kind))
        if Path(event['cwd']).resolve() != scope.root or Path.cwd().resolve() != scope.root:
            return
        ensure_provenance(conn)
        if kind == 'SessionStart':
            if scope.expected_session in (None, session):
                start(conn, args, scope, session, event, observed_at)
            return
        generation = conn.execute(f'''SELECT * FROM {TABLE} WHERE launch=? AND session=?
            AND project_id=? AND member_id IS ? AND terminal=? AND harness=? AND active=1''',
                                  (scope.launch, hashed(session), scope.project, scope.member,
                                   scope.terminal, PROVIDERS[args.harness])).fetchone()
        if not generation:
            return
        key = generation['generation']
        if kind in CLAUDE_TOOL_EVENTS:
            remember_witness(conn, key, event.get('tool_use_id'))
            return
        if kind == 'Stop' and args.harness == 'codex':
            remember_witness(conn, key, event.get('turn_id'))
        publish(conn, args, scope, generation, event, session)
        if kind == 'SessionEnd':
            conn.execute(f'DELETE FROM {PENDING} WHERE generation=?', (key,))
            conn.execute(f'UPDATE {TABLE} SET active=0 WHERE generation=?', (key,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--harness', choices=PROVIDERS, required=True)
    args = parser.parse_args()
    observed_at = time.time()
    try:
        raw = sys.stdin.buffer.read(MAX_HOOK + 1)
        if len(raw) > MAX_HOOK or find_spec('ltc_usage_attribution') is None:
            return
        event = json.loads(raw)
        with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=rw', uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            observe(conn, args, event, observed_at)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError,
            sqlite3.Error, subprocess.SubprocessError):
        # Usage evidence is advisory. Never surface hook payloads or transcript paths.
        return


if __name__ == '__main__':
    main()
