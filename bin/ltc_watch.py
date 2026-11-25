#!/usr/bin/env python3
"""Record Cook transitions and let the bound Chef retrieve project updates."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import ltc_lavish_inbox as lavish_inbox
from ltc_mail_client import broker_for, storage_path
from ltc_mail_signal import mail_signal
from ltc_mail_wake import deliver
from ltc_message_binding import verify_process_origin
from ltc_endpoint import chef_binding, verify_callback, verify_live_binding
from ltc_registry import cleanup_report_condition, has_reports
from ltc_status import inspect_run, launch_evidence, stale_start
from ltc_watch_core import CoreError, existing_core, get_terminal, send_idle_notice

ROOT = Path(__file__).resolve().parent.parent


def schema(conn):
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS watch_targets (
        project_id INTEGER PRIMARY KEY REFERENCES projects(id), chef TEXT NOT NULL,
        session TEXT NOT NULL, space TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS watch_observations (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS watch_launch_observations (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS watch_events (
        id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
        run_id INTEGER NOT NULL REFERENCES cook_runs(id), state TEXT NOT NULL,
        delivered INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    ''')


def call_hc(session, *args, timeout=10):
    env = dict(os.environ, HC_SESSION=session)
    env.pop('HC_SOCKET', None)
    return subprocess.run(['hc', *args], env=env, text=True, capture_output=True, check=True, timeout=timeout)


def info(session, terminal):
    result = json.loads(call_hc(session, 'get', terminal).stdout)
    if not isinstance(result, dict):
        raise ValueError('Invalid Herdr response')
    return result


def watcher_name(db, project_id):
    suffix = hashlib.sha256((str(db) + ':' + str(project_id)).encode()).hexdigest()[:16]
    return 'ltc-watch-' + suffix


def watcher_running(lock_path):
    try:
        with lock_path.open('rb') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def start_watcher(db, project, binding, *, legacy_owner=None, core=None):
    chef, session, _, token = binding
    name = watcher_name(db, project['id'])
    script = str(Path(__file__).resolve())
    labels = {'ltc.watch.registry': token, 'ltc.watch.project': str(project['id'])}
    args = [script, '--db', str(db), 'supervise', project['name']]
    legacy_args = [script, '--db', str(db), 'run', project['name']]
    lock_path = db.parent / ('.' + name + '.lock')

    def existing_watcher():
        try:
            existing = core.get(name) if core is not None else info(session, name)
        except subprocess.CalledProcessError as error:
            if error.returncode != 3:
                raise
            return None
        if existing is None or existing.get('state') == 'finished':
            return None
        live_labels = existing.get('labels') or {}
        commands = (existing.get('argv') or [], (existing.get('foreground') or {}).get('argv') or [])
        if (existing.get('state') != 'live'
                or any(live_labels.get(k) != v for k, v in labels.items())
                or not any(script in argv for argv in commands)):
            raise ValueError('Watcher name is already in use by another terminal')
        return existing

    def supervised(existing):
        return (existing.get('argv') or [])[1:] == args

    # Serialize lookup and creation across bind, committed sends and login ticks.
    with lock_path.with_suffix('.start.lock').open('a') as start_lock:
        try:
            fcntl.flock(start_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'starting', 'chef': chef}
        existing = existing_watcher()
        replaced = None
        if existing is not None:
            address = existing.get('address')
            if supervised(existing):
                return {'status': 'already_running', 'watcher': address, 'chef': chef}
            if (legacy_owner is None or not isinstance(address, str) or not re.fullmatch(r't[a-z0-9]+', address)
                    or address == chef or existing.get('name') != name or existing.get('status') is not None
                    or type(existing.get('created_ms')) is not int or type(existing.get('pid')) is not int
                    or existing.get('cwd') != legacy_owner[1] or (existing.get('argv') or [])[1:] != legacy_args
                    or not watcher_running(lock_path)):
                raise ValueError(f'Legacy watcher {address} requires replacement by its operator')
            conn, _ = legacy_owner
            owner = verify_live_binding(project['id'], binding)
            verify_process_origin(owner)
            confirm = existing_watcher()
            identity = ('address', 'created_ms', 'pid', 'argv', 'status', 'cwd', 'labels', 'name')
            if (chef_binding(conn, project['id']) != binding or confirm is None
                    or any(confirm.get(key) != existing.get(key) for key in identity)):
                raise ValueError('Watcher or Chef identity changed before migration')
            # The exact legacy worker is a Python program in its own PTY. Use
            # its normal interrupt and wait for evidence of exit before starting.
            call_hc(session, 'keys', address, 'ctrl+c')
            deadline = time.monotonic() + 5
            while existing_watcher() is not None or watcher_running(lock_path):
                if time.monotonic() >= deadline:
                    raise ValueError(f'Legacy watcher {address} did not exit after interrupt')
                time.sleep(0.1)
            replaced = address
        if watcher_running(lock_path) or watcher_running(lock_path.with_suffix('.supervise.lock')):
            raise ValueError('Project lock is held without a verified watcher in the bound Herdr session')
        cmd = ['run', '--bg', '--no-parent', '--outlive-parent', '--no-notify', '--name', name, '--cwd', str(ROOT),
               '--label', 'ltc.watch.registry=' + token, '--label', 'ltc.watch.project=' + str(project['id']),
               '--', sys.executable, *args]
        try:
            if core is None:
                response = json.loads(call_hc(session, *cmd, timeout=30).stdout)
            else:
                response = core.run_watcher([sys.executable, *args], name, labels, ROOT)
        except (subprocess.SubprocessError, CoreError) as error:
            if isinstance(error, CoreError) and error.kind != 'name_taken':
                raise
            existing = existing_watcher()
            if existing is None or not supervised(existing):
                raise
            return {'status': 'already_running', 'watcher': existing.get('address'), 'chef': chef}
        result = {'status': 'started', 'watcher': response, 'chef': chef}
        if replaced is not None:
            result['replaced'] = replaced
        return result


def ensure_bound_watcher(db, project_id, *, expected_endpoint=None, core=None):
    """Recover a missing watcher for a verified project binding."""
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        project = conn.execute('SELECT id, name, path FROM projects WHERE id=?', (project_id,)).fetchone()
        binding = chef_binding(conn, project_id)
        if expected_endpoint is not None and binding[:3] != expected_endpoint:
            raise ValueError('Chef binding differs from the verified login tab')
        if core is not None and expected_endpoint is None:
            raise ValueError('A reused Core connection requires its verified Chef endpoint')
        with (nullcontext(core) if core is not None else existing_core(binding[1])) as attached:
            terminal = verify_live_binding(project_id, binding, get_terminal=lambda _, address: attached.get(address))
            cwd = terminal.get('cwd')
            if cwd is not None and (not isinstance(cwd, str)
                                    or Path(cwd).resolve() != Path(project['path']).resolve(strict=True)):
                raise ValueError('Live Chef checkout differs from the project checkout')
            if chef_binding(conn, project_id) != binding:
                raise ValueError('Chef binding changed during watcher recovery')
            return start_watcher(db, project, binding, core=attached)


def supervise(db, project):
    argv = [sys.executable, str(Path(__file__).resolve()), '--db', str(db), 'run', project]
    while True:
        result = subprocess.run(argv)
        print(f'ltc-watch: worker exited ({result.returncode}); restarting in 2s', file=sys.stderr, flush=True)
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.environ.get('LTC_DB', str(ROOT / '.letthemcook' / 'registry.sqlite3')))
    commands = parser.add_subparsers(dest='command', required=True)
    start = commands.add_parser('start', help='Register this Chef and start its watcher')
    start.add_argument('project')
    run = commands.add_parser('run', help='Run the watcher loop')
    run.add_argument('project')
    run.add_argument('--interval', type=int, default=15)
    run.add_argument('--once', action='store_true', help='Record one observation cycle, then exit')
    commands.add_parser('supervise', help='Keep the project watcher worker running').add_argument('project')
    inbox = commands.add_parser('inbox', help='Read new Cook report IDs and transitions from the bound Chef terminal')
    inbox.add_argument('project')
    inbox.add_argument('--recent', action='store_true', help='Re-read recent entries without acknowledging them')
    args = parser.parse_args()
    if args.command == 'run' and args.interval < 1:
        parser.error('--interval must be positive')
    db = Path(args.db).expanduser().resolve()
    if not db.is_file():
        raise ValueError('Registry not found')
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    schema(conn)
    conn.commit()
    project = conn.execute('SELECT id, name, space, path FROM projects WHERE name = ?', (args.project,)).fetchone()
    identity = conn.execute('SELECT token FROM registry_identity WHERE id = 1').fetchone()
    if project is None or identity is None or not project['space']:
        raise ValueError('Project, Space, or registry identity not found')
    token = identity['token']
    project_id = project['id']
    lock_path = db.parent / ('.' + watcher_name(db, project_id) + '.lock')
    if args.command == 'inbox':
        print(json.dumps(read_inbox(conn, project_id, args.recent)))
        return 0
    if args.command == 'supervise':
        conn.close()
        with lock_path.with_suffix('.supervise.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Another watcher supervisor already holds the project lock') from None
            supervise(db, args.project)
        return 0
    chef_labels = {'ltc.chef.registry': token, 'ltc.chef.project': str(project_id), 'herdr.space': project['space']}
    if args.command == 'start':
        chef = os.environ.get('HC_TERMINAL_ID')
        session = os.environ.get('HC_SESSION') or 'default'
        if not chef or os.environ.get('HC_SOCKET'):
            raise ValueError('Start from the Chef Herdr terminal without an HC_SOCKET override')
        current = info(session, chef)
        labels = current.get('labels') or {}
        if current.get('address') != chef or current.get('state') != 'live' or labels.get('herdr.space') != project['space']:
            raise ValueError('Chef terminal is not live in the registered Space')
        if any(labels.get(k) not in (None, v) for k, v in chef_labels.items()):
            raise ValueError('Chef terminal is already assigned to another project or registry')
        binding = (chef, session, project['space'], token)
        registered = conn.execute('SELECT chef, session, space FROM watch_targets WHERE project_id=?',
                                  (project_id,)).fetchone()
        root = str(Path(project['path']).resolve())
        legacy_owner = ((conn, root) if registered and tuple(registered) == binding[:3]
                        and current.get('cwd') == root and all(labels.get(k) == v for k, v in chef_labels.items())
                        else None)
        call_hc(session, 'label', chef, *(k + '=' + v for k, v in chef_labels.items()))
        conn.execute('''INSERT INTO watch_targets (project_id, chef, session, space) VALUES (?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET chef=excluded.chef, session=excluded.session, space=excluded.space''',
                     (project_id, chef, session, project['space']))
        conn.commit()
        print(json.dumps(start_watcher(db, project, binding, legacy_owner=legacy_owner)))
        return 0

    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another watcher already holds the project lock')
        watch(conn, db, project_id, token, args)
    return 0


def watch(conn, db, project_id, token, args):
    storage = storage_path(db)
    next_observation = time.monotonic()
    broker = None
    wake_outcomes = {}
    lookup = None if args.once else get_terminal
    notice = None if args.once else send_idle_notice
    # A worker can live across a checkout update. The supervisor reloads the
    # worker after it releases its lock, including changes in imported adapters.
    sources = {Path(module.__file__).resolve() for module in tuple(sys.modules.values())
               if getattr(module, '__file__', None)
               and Path(module.__file__).resolve().parent == ROOT / 'bin'}
    revision = {path: path.stat().st_mtime_ns for path in sources}
    with mail_signal(storage) as wake:
        while True:
            if time.monotonic() >= next_observation:
                if any(path.stat().st_mtime_ns != modified for path, modified in revision.items()):
                    return
                try:
                    observe(conn, project_id, token, get_terminal=lookup)
                except (OSError, sqlite3.Error, subprocess.SubprocessError) as error:
                    if args.once:
                        raise
                    print(f'ltc-watch: observation failed: {error}', file=sys.stderr, flush=True)
                next_observation = time.monotonic() + args.interval
            try:
                if broker is None and storage.is_dir():
                    broker = broker_for(db)
                if broker is not None:
                    outcomes = deliver(conn, broker, project_id, token, call_hc, get_terminal=lookup, send_notice=notice)
                    for address, reason in outcomes.items():
                        if wake_outcomes.get(address) != reason:
                            print(f'ltc-watch: mail wake {address} {reason}', file=sys.stderr, flush=True)
                    wake_outcomes = outcomes
            except (OSError, ValueError, sqlite3.Error):
                broker = None
                print('ltc-watch: mail wake unavailable', file=sys.stderr, flush=True)
            if args.once:
                return
            wake(max(0, next_observation - time.monotonic()))


def observe(conn, project_id, token, *, get_terminal=None):
    runs = [dict(row) for row in conn.execute('''SELECT cook_runs.* FROM cook_runs
        JOIN tasks ON tasks.id = cook_runs.task_id AND tasks.project_id = cook_runs.project_id
        WHERE cook_runs.project_id = ?
        AND tasks.status NOT IN ('done', 'cancelled') ORDER BY cook_runs.id''', (project_id,))]
    # Read the launch identity before dispatching terminal checks to worker
    # threads. A retried launch may reuse a run ID with a new generation.
    for run in runs:
        if launch := launch_evidence(conn, run['id']):
            run['launch'] = launch
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda run: inspect_run(run, token, get_terminal=get_terminal)['terminal_status']
                                 if run['terminal'] else None, runs))
    for run, status in zip(runs, statuses):
        # Do not turn a slow Herdr response into an event for a launch that
        # was replaced while the request was in flight. Keep the write lock
        # only for this local recheck and the event writes, never for Herdr.
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('''SELECT cook_runs.* FROM cook_runs
                JOIN tasks ON tasks.id=cook_runs.task_id AND tasks.project_id=cook_runs.project_id
                WHERE cook_runs.id=? AND cook_runs.project_id=?
                AND tasks.status NOT IN ('done','cancelled')''', (run['id'], project_id)).fetchone()
            if (current is None or dict(current) != {k: v for k, v in run.items() if k != 'launch'}
                    or launch_evidence(conn, run['id']) != run.get('launch')):
                continue
            record_observation(conn, project_id, run, status)


def record_observation(conn, project_id, run, status):
    launch_state = None
    if stale_start(run):
        launch_state = 'stale_start_without_terminal'
    elif run['launch_state'] in ('failed', 'unknown', 'delivery_failed'):
        launch_state = 'launch_' + run['launch_state']
    if launch_state:
        previous_launch = conn.execute('SELECT state FROM watch_launch_observations WHERE run_id = ?', (run['id'],)).fetchone()
        if previous_launch is None or previous_launch['state'] != launch_state:
            conn.execute('''INSERT INTO watch_launch_observations (run_id, state) VALUES (?, ?)
                ON CONFLICT(run_id) DO UPDATE SET state=excluded.state''', (run['id'], launch_state))
            conn.execute('INSERT INTO watch_events (project_id, run_id, state) VALUES (?, ?, ?)', (project_id, run['id'], launch_state))
    if not run['terminal']:
        return
    if status['state'] == 'unknown':
        observation = 'unknown:' + status['reason']
    elif status['state'] == 'finished':
        observation = 'terminal_finished'
    elif status.get('agent') in ('done', 'blocked', 'error'):
        observation = 'agent_' + status['agent']
    else:
        observation = 'active'
    previous = conn.execute('SELECT state FROM watch_observations WHERE run_id = ?', (run['id'],)).fetchone()
    if previous is None or previous['state'] != observation:
        conn.execute('''INSERT INTO watch_observations (run_id, state) VALUES (?, ?)
            ON CONFLICT(run_id) DO UPDATE SET state=excluded.state''', (run['id'], observation))
        if observation != 'active':
            conn.execute('INSERT INTO watch_events (project_id, run_id, state) VALUES (?, ?, ?)', (project_id, run['id'], observation))


def read_inbox(conn, project_id, recent):
    chef = os.environ.get('HC_TERMINAL_ID')
    if not chef:
        raise ValueError('Read the inbox from the bound Chef terminal')
    binding = verify_callback(conn, project_id, chef)
    # Claim only if the verified endpoint still owns this project.
    with conn:
        conn.execute('BEGIN' if recent else 'BEGIN IMMEDIATE')
        if chef_binding(conn, project_id) != binding:
            raise ValueError('Chef binding changed during inbox verification')
        scope = """JOIN cook_runs r ON r.id=item.run_id
            JOIN tasks t ON t.id=r.task_id AND t.project_id=r.project_id
            JOIN projects p ON p.id=r.project_id
            WHERE p.id=?"""
        active = """r.space=p.space AND t.status NOT IN ('done','cancelled')
            AND NOT EXISTS (SELECT 1 FROM cook_runs newer WHERE newer.project_id=r.project_id
                AND newer.worktree=r.worktree AND newer.id>r.id)"""

        def entries(table, flag, extra):
            where = scope
            if not recent:
                eligible = active if table == 'watch_events' else f'({active}) OR {cleanup_report_condition(conn)}'
                where += f' AND item.{flag}=0 AND ({eligible})'
            if table == 'watch_events':
                where += ' AND item.project_id=r.project_id'
            order = 'DESC' if recent else 'ASC'
            rows = conn.execute(f"""SELECT item.id, r.id AS run_id, t.id AS task_id {extra}
                FROM {table} item {where} ORDER BY item.id {order} LIMIT 20""", (project_id,)).fetchall()
            if not recent:
                conn.executemany(f'UPDATE {table} SET {flag}=1 WHERE id=?', [(row['id'],) for row in rows])
            return [dict(row) for row in rows]

        events = entries('watch_events', 'delivered', ', item.state')
        reports = entries('cook_reports', 'notified', '') if has_reports(conn) else []
        result = {'events': events, 'reports': reports}
        if lavish_inbox.has_inbox(conn):
            address, session, space, _ = binding
            agent = lavish_inbox.Agent(session, address, space)
            result['lavish_batches'] = lavish_inbox.pending(conn, project_id, None, agent,
                                                            all_members=True, offer=not recent)
        return result


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'ltc-watch: {error}', file=sys.stderr)
        sys.exit(1)
