#!/usr/bin/env python3
"""Operate on a Cook only after checking its recorded identity in Herdr."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from ltc_registry import cleanup_report_condition, ensure_reports, has_reports
from ltc_launch import task_lock
from ltc_lavish_inbox import verify_cook_close
from ltc_services import preview_withdrawn
from ltc_space_migration import retained_worktree
from ltc_status import inspect_terminal, launch_evidence, terminal_env
from ltc_worktree import inspect, removal_evidence, removal_verified, verify_retention
from ltc_workspace import member_for_run

ROOT = Path(__file__).resolve().parent.parent
ERRORS = (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError)


class HerdrCoreLockAccessDenied(ValueError):
    """Herdr reported a permission error opening its core lock."""


def open_registry(path, *, write=True):
    db = Path(path).expanduser().resolve()
    if not db.is_file():
        raise ValueError('Registry not found')
    mode = 'rw' if write else 'ro'
    conn = sqlite3.connect(db.as_uri() + '?mode=' + mode, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def has_table(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def get_run(conn, run_id):
    row = conn.execute('''SELECT cook_runs.*, tasks.status AS task_status, projects.path AS project_path,
        projects.space AS current_space, registry_identity.token
        FROM cook_runs JOIN tasks ON tasks.id = cook_runs.task_id
        JOIN projects ON projects.id = cook_runs.project_id AND tasks.project_id = projects.id
        CROSS JOIN registry_identity WHERE cook_runs.id = ? AND registry_identity.id = 1''', (run_id,)).fetchone()
    if row is None:
        raise ValueError('Run or registry identity not found')
    run = dict(row)
    if launch := launch_evidence(conn, run_id):
        run['launch'] = launch
    return run


def checked_terminal(run, token, *, verify_absent=False, with_terminal=False, get_terminal=None):
    status, terminal = inspect_terminal(run, token, verify_absent=verify_absent, get_terminal=get_terminal)
    if status['state'] == 'absent':
        return (status, terminal) if with_terminal else status
    if not terminal:
        error = (HerdrCoreLockAccessDenied if status['reason'] == 'herdr_core_lock_access_denied'
                 else ValueError)
        raise error(f"Run {run['id']} terminal could not be verified ({status['reason']})")
    if (terminal.get('labels') or {}).get('ltc.claude.session') != run.get('claude_session_id'):
        raise ValueError(f"Run {run['id']} terminal conversation identity changed")
    return (status, terminal) if with_terminal else status


def hc_action(run, action, *args):
    try:
        subprocess.run(['hc', action, run['terminal'], *args], env=terminal_env(run), check=True,
                       capture_output=action != 'send', text=True, timeout=10,
                       pass_fds=(run['_operation_fd'],) if '_operation_fd' in run else ())
    except subprocess.CalledProcessError as error:
        diagnostic = (error.stderr or '').strip()
        raise ValueError(f"Herdr {action} failed for run {run['id']} (exit {error.returncode})"
                         + (f': {diagnostic}' if diagnostic else '')) from error


def is_closed(conn, run_id):
    return has_table(conn, 'closed_runs') and conn.execute(
        'SELECT 1 FROM closed_runs WHERE run_id=?', (run_id,)).fetchone()


def removal_boundary(conn, worktree):
    boundary = 0
    if has_table(conn, 'closed_runs'):
        columns = {row[1] for row in conn.execute('PRAGMA table_info(closed_runs)')}
        # Old close receipts implied removal, including receipts created before
        # last_run_id existed. Terminal-only receipts never end a lifecycle.
        last_run = 'COALESCE(c.last_run_id,c.run_id)' if 'last_run_id' in columns else 'c.run_id'
        if 'terminal_only' in columns:
            last_run = f'CASE WHEN c.terminal_only=0 THEN {last_run} END'
        boundary = conn.execute(f'''SELECT COALESCE(MAX({last_run}), 0)
            FROM closed_runs c JOIN cook_runs r ON r.id=c.run_id WHERE r.worktree=?''', (worktree,)).fetchone()[0]
    if has_table(conn, 'removed_worktrees'):
        boundary = max(boundary, conn.execute('SELECT COALESCE(MAX(run_id), 0) FROM removed_worktrees WHERE worktree=?',
                                              (worktree,)).fetchone()[0])
    return boundary


def pending_legacy_close(conn, worktree):
    if has_table(conn, 'pending_closes'):
        return conn.execute('SELECT * FROM pending_closes WHERE worktree=?', (worktree,)).fetchone()
    return None


def ensure_closed(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS closed_runs (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id),
        closed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_run_id INTEGER,
        terminal_only INTEGER NOT NULL DEFAULT 0)''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(closed_runs)')}
    if 'last_run_id' not in columns:
        conn.execute('ALTER TABLE closed_runs ADD COLUMN last_run_id INTEGER')
    if 'terminal_only' not in columns:
        conn.execute('ALTER TABLE closed_runs ADD COLUMN terminal_only INTEGER NOT NULL DEFAULT 0')


def run_identity(run, checkout):
    keys = ('id', 'task_id', 'project_id', 'space', 'token', 'hc_session',
            'terminal', 'worktree', 'base', 'member_id', 'claude_session_id')
    return {key: run.get(key) for key in keys} | {'checkout': checkout}


def cancelled_launch_identity(conn, run):
    if run['task_status'] != 'cancelled':
        return None
    launch = run.get('launch')
    if not (run['terminal'] and launch and launch['stage'] == 'terminal_created'
            and launch['terminal_intent_at'] is not None and launch['terminal_at'] is not None
            and all(launch[key] is None for key in ('harness_at', 'delivery_at', 'ack_at'))
            and run['launch_state'] in ('started', 'delivery_failed')):
        raise ValueError('Cancelled close requires a recorded terminal with no readiness, delivery or ACK receipt')
    if launch['blocked']:
        raise ValueError('Inspect the blocked Cook launch before closing')
    if has_reports(conn) and conn.execute(f'''SELECT 1 FROM cook_reports item
            WHERE run_id=? AND NOT ({cleanup_report_condition(conn)})''', (run['id'],)).fetchone():
        raise ValueError('A saved work report requires preserving the cancelled Cook terminal for review')
    return [launch['generation'], launch['delivery']]


def verify_close(conn, run, checkout, *, recovery=False):
    pending = pending_legacy_close(conn, run['worktree'])
    cancelled = run['task_status'] == 'cancelled'
    if cancelled and pending:
        raise ValueError('Cancelled close cannot reconcile a legacy worktree removal')
    status, terminal = checked_terminal(run, run['token'], verify_absent=recovery, with_terminal=True)
    if pending:
        identity = json.dumps([run[k] for k in ('id', 'task_id', 'project_id', 'space', 'token',
                                                'hc_session', 'terminal', 'base')] + [run.get('member_id'), checkout])
        if pending['identity'] != identity or status['state'] not in ('finished', 'absent'):
            raise ValueError('Pending legacy close belongs to a different run identity or terminal state')
    if cancelled and terminal is not None:
        first = terminal.get('first_message')
        sent = first.get('sent') if isinstance(first, dict) else None
        recorded_failure = (run['launch_state'] == 'delivery_failed'
                            and run['launch']['problem'] == 'brief_delivery_failed')
        if terminal.get('cwd') != run['worktree']:
            raise ValueError('Cancelled Cook terminal worktree could not be verified')
        if (terminal.get('status') is not None
                or not (sent is False or (first is None and recorded_failure))):
            raise ValueError('Cancelled Cook requires explicit failed delivery and no agent activity')
    elif status['state'] == 'live' and status['agent'] not in ('idle', 'done'):
        raise ValueError(f"Cook is not verified idle or done (agent state {status['agent'] or 'unknown'})")
    if status['state'] != 'absent':
        verify_cook_close(conn, run)
    return status['state'], pending['last_run_id'] if pending else None


def close_terminal(conn, run, checkout, expected):
    cancelled_launch = cancelled_launch_identity(conn, run)
    if cancelled_launch != expected.get('cancelled_launch'):
        raise ValueError('Close eligibility changed since preparation')
    state, legacy_boundary = verify_close(conn, run, checkout, recovery=True)
    if legacy_boundary != expected['legacy_boundary']:
        raise ValueError('Legacy close state changed since preparation')
    if state == 'live':
        hc_action(run, 'kill')
        after_kill = (verify_close(conn, run, checkout)[0] if cancelled_launch
                      else checked_terminal(run, run['token'])['state'])
        if after_kill != 'finished':
            raise ValueError('Cook terminal did not finish')
    if state != 'absent':
        hc_action(run, 'rm')
        if checked_terminal(run, run['token'], verify_absent=True)['state'] != 'absent':
            raise ValueError('Herdr still lists the terminal after removal')
    return state == 'absent', legacy_boundary


def receipt_close(conn, run, legacy_boundary):
    conn.execute('INSERT INTO closed_runs (run_id,last_run_id,terminal_only) VALUES (?,?,?)',
                 (run['id'], legacy_boundary, int(legacy_boundary is None)))
    if legacy_boundary is not None:
        conn.execute('DELETE FROM pending_closes WHERE run_id=?', (run['id'],))


def finish_close(conn, run, checkout, expected):
    reconciled, legacy_boundary = close_terminal(conn, run, checkout, expected)
    receipt_close(conn, run, legacy_boundary)
    return {'state': 'closed', 'reconciled': reconciled}


def verify_cleanup(conn, run, checkout, *, discard):
    worktree = run['worktree']
    if retained_worktree(conn, worktree):
        raise ValueError('Migrated worktree is retained; a separately reviewed release is required before cleanup')
    boundary = removal_boundary(conn, worktree)
    if pending_legacy_close(conn, worktree):
        raise ValueError('An earlier cleanup removed the worktree; finish its legacy terminal close')
    if has_table(conn, 'managed_caches') and conn.execute(
            '''SELECT 1 FROM managed_caches c JOIN cook_runs r ON r.id=c.run_id
            WHERE r.worktree=? AND r.id>?''', (worktree, boundary)).fetchone():
        raise ValueError('Worktree has a managed cache; use the accepted finalization path')
    if run['task_status'] not in (('done', 'cancelled') if discard else ('done',)):
        raise ValueError('Task is not marked done; user acceptance is required before cleanup')
    db = Path(conn.execute('PRAGMA database_list').fetchone()[2])
    preview_withdrawn(db, run['project_id'], run['task_id'])
    runs = [dict(row) for row in conn.execute(
        '''SELECT *, (CAST(strftime('%s', created_at) AS INTEGER) + 1) * 1000000000 AS launch_ns
        FROM cook_runs WHERE worktree=? AND id>? ORDER BY id''', (worktree, boundary))]
    if runs[-1]['id'] != run['id']:
        raise ValueError('A newer run exists for this worktree; use the latest run ID')
    for record in runs:
        if any(record.get(key) != run.get(key) for key in ('task_id', 'project_id', 'member_id', 'base')):
            raise ValueError('Worktree run ownership or base is inconsistent')
        if is_closed(conn, record['id']) or (not record['terminal'] and record['launch_state'] == 'failed'):
            continue
        record['launch'] = launch_evidence(conn, record['id'])
        if checked_terminal(record, run['token'])['state'] != 'finished':
            raise ValueError(f"Run {record['id']} still has a live Cook terminal")
    report = inspect(checkout, worktree, run['base'])
    if not report['safe_to_remove'] and not discard:
        reasons = {
            'dirty': 'tracked, untracked or ignored changes',
            'commit_on_main': 'Cook HEAD is not an ancestor of main',
            'base_in_history': 'recorded base is not an ancestor of Cook HEAD',
            'changed_paths_match_main': 'changed paths differ from main',
        }
        failures = [reason for key, reason in reasons.items() if report[key] == (key == 'dirty')]
        raise ValueError('Worktree is unsafe to remove: ' + ', '.join(failures))
    origin = conn.execute('SELECT * FROM worktree_origins WHERE run_id=?', (runs[0]['id'],)).fetchone() \
        if has_table(conn, 'worktree_origins') else None
    now_ns = time.time_ns()
    if origin and runs[-1]['id'] == runs[0]['id']:
        # The creation receipt was written after the first launch reservation.
        launch_ns = origin['created_at']
    else:
        launch_ns = runs[-1]['launch_ns']
    admin = verify_retention(worktree, origin, launch_ns, now_ns)
    discarded = discard and not report['safe_to_remove']
    return removal_evidence(report, admin, origin['token'], discarded)


def remove_worktree(checkout, worktree, *, discarded, pass_fds=()):
    command = ['git', '-c', 'core.fsmonitor=false', '-C', checkout, 'worktree', 'remove']
    if discarded:
        command.append('--force')
    subprocess.run(command + ['--', worktree], check=True, capture_output=True, text=True, timeout=60,
                   pass_fds=pass_fds)


def finish_cleanup(conn, run, checkout, expected, *, discard, operation_fd):
    absent = removal_verified(checkout, expected)
    if not absent:
        current = verify_cleanup(conn, run, checkout, discard=discard)
        if current != expected:
            raise ValueError('Worktree identity or removal conditions changed since cleanup preparation')
        remove_worktree(checkout, run['worktree'], discarded=expected['discarded'], pass_fds=(operation_fd,))
        if not removal_verified(checkout, expected):
            raise ValueError('Git still lists the worktree after removal')
    conn.execute('INSERT INTO removed_worktrees (run_id,worktree) VALUES (?,?)', (run['id'], run['worktree']))
    return {'state': 'removed', 'removed_worktree': run['worktree'], 'reconciled': absent,
            'discarded_changes': expected['discarded']}


def refusal_reason(error):
    reason = str(error)
    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
        diagnostic = error.stderr
        if isinstance(diagnostic, bytes):
            diagnostic = os.fsdecode(diagnostic)
        reason += ': ' + diagnostic.strip()
    return reason


def record_refusal(conn, run, operation, reason, batch_id=None):
    ensure_reports(conn)
    outcome = f"Refused {operation} for worktree {run['worktree']}"
    if batch_id is not None:
        outcome += f' (weekly cleanup batch {batch_id})'
    validation = f"Task #{run['task_id']}, run #{run['id']}. Review the current state before retrying. Reason: {reason}"
    conn.execute('''INSERT OR IGNORE INTO cook_reports(run_id,outcome,validation,review_url)
        VALUES (?,?,?,'')''', (run['id'], outcome[:4000], validation[:4000]))
    report_id = conn.execute("""SELECT id FROM cook_reports WHERE run_id=? AND outcome=?
        AND validation=? AND review_url=''""", (run['id'], outcome[:4000], validation[:4000])).fetchone()[0]
    conn.execute('UPDATE cook_reports SET notified=0 WHERE id=?', (report_id,))
    conn.execute('''CREATE TABLE IF NOT EXISTS cleanup_reports (
        report_id INTEGER PRIMARY KEY REFERENCES cook_reports(id))''')
    conn.execute('INSERT OR IGNORE INTO cleanup_reports VALUES (?)', (report_id,))
    return report_id


def select_checkout(conn, run):
    if run['space'] != run['current_space']:
        raise ValueError('Project Space changed; inspect before acting')
    member = member_for_run(conn, run)
    return member['path'] if member else run['project_path']


def completed(conn, run, operation):
    if operation == 'close':
        if run['task_status'] not in ('done', 'cancelled'):
            raise ValueError('Task is not marked done; user acceptance is required before closing')
        if is_closed(conn, run['id']):
            return {'state': 'already_closed'}
    elif run['id'] <= removal_boundary(conn, run['worktree']):
        return {'state': 'already_removed'}
    return None


def pending_operation(conn, run, checkout, operation):
    if not has_table(conn, 'cleanup_intents'):
        return None
    pending = conn.execute('SELECT * FROM cleanup_intents WHERE operation=? AND run_id=?',
                           (operation, run['id'])).fetchone()
    if pending and json.loads(pending['identity']) != run_identity(run, checkout):
        raise ValueError('Pending operation belongs to a different recorded identity')
    return json.loads(pending['evidence']) if pending else None


def prepare_operation(conn, run, checkout, operation, *, discard, plan):
    if operation == 'close':
        cancelled_launch = cancelled_launch_identity(conn, run)
        _, legacy_boundary = verify_close(conn, run, checkout)
        evidence = {'legacy_boundary': legacy_boundary}
        if cancelled_launch:
            evidence['cancelled_launch'] = cancelled_launch
        ensure_closed(conn)
    else:
        evidence = verify_cleanup(conn, run, checkout, discard=discard)
        if plan:
            return {'state': 'eligible'}
        conn.execute('''CREATE TABLE IF NOT EXISTS removed_worktrees (
            run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), worktree TEXT NOT NULL,
            removed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS cleanup_intents (
        operation TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES cook_runs(id),
        identity TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(operation,run_id))''')
    conn.execute('INSERT INTO cleanup_intents VALUES (?,?,?,?)',
                 (operation, run['id'], json.dumps(run_identity(run, checkout)), json.dumps(evidence)))
    return None


def result_for_run(conn, run, result, batch_id):
    result = {'run_id': run['id'], 'task_id': run['task_id'], 'worktree': run['worktree'], **result}
    if batch_id is not None:
        conn.execute('UPDATE cleanup_items SET result=? WHERE batch_id=? AND run_id=?',
                     (json.dumps(result), batch_id, run['id']))
    return result


def run_operation(conn, run_id, operation, *, discard, plan, batch_id, operation_fd=None):
    with conn:
        conn.execute('BEGIN IMMEDIATE' if not plan else 'BEGIN')
        run = get_run(conn, run_id)
        checkout = select_checkout(conn, run)
        result = completed(conn, run, operation)
        if result:
            return result_for_run(conn, run, result, batch_id)
        if has_table(conn, 'cook_finalizations') and conn.execute(
                'SELECT 1 FROM cook_finalizations WHERE run_id=?', (run_id,)).fetchone():
            raise ValueError('Use finalize with the recorded acceptance and integration commits')
        pending = pending_operation(conn, run, checkout, operation)
        if pending is None:
            result = prepare_operation(conn, run, checkout, operation, discard=discard, plan=plan)
            if result:
                return result_for_run(conn, run, result, batch_id)
        elif plan:
            if removal_verified(checkout, pending):
                return result_for_run(conn, run, {'state': 'pending_confirmation'}, batch_id)
            if verify_cleanup(conn, run, checkout, discard=discard) != pending:
                raise ValueError('Worktree identity or removal conditions changed since cleanup preparation')
            return result_for_run(conn, run, {'state': 'eligible'}, batch_id)

    # Commit identity evidence before crossing into Herdr or Git. A fresh
    # write transaction serializes retries and revalidates after this gap.
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        run = get_run(conn, run_id)
        checkout = select_checkout(conn, run)
        result = completed(conn, run, operation)
        if result:
            return result_for_run(conn, run, result, batch_id)
        pending = pending_operation(conn, run, checkout, operation)
        if pending is None:
            raise ValueError('Durable operation intent is missing')
        if operation == 'close':
            run['_operation_fd'] = operation_fd
            result = finish_close(conn, run, checkout, pending)
        else:
            result = finish_cleanup(conn, run, checkout, pending, discard=discard, operation_fd=operation_fd)
        conn.execute('DELETE FROM cleanup_intents WHERE operation=? AND run_id=?', (operation, run_id))
        return result_for_run(conn, run, result, batch_id)


def perform(conn, run_id, operation, *, discard=False, plan=False, batch_id=None):
    try:
        if plan:
            return run_operation(conn, run_id, operation, discard=discard, plan=True, batch_id=batch_id)
        db = Path(conn.execute('PRAGMA database_list').fetchone()[2])
        with task_lock(db, get_run(conn, run_id)['task_id']) as fd:
            if fd is None:
                raise ValueError('Another operation is active for this task; retry after it finishes')
            return run_operation(conn, run_id, operation, discard=discard, plan=False,
                                 batch_id=batch_id, operation_fd=fd)
    except ERRORS as error:
        # Roll back the receipt, batch item and intent deletion together.
        # Record the refusal independently of the failed transaction.
        with conn:
            conn.execute('BEGIN' if plan else 'BEGIN IMMEDIATE')
            run = get_run(conn, run_id)
            result = {'state': 'refused', 'reason': refusal_reason(error)}
            if not plan:
                result['report_id'] = record_refusal(conn, run, operation, result['reason'], batch_id)
            retry_batch = batch_id is not None and isinstance(error, sqlite3.Error)
            result = result_for_run(conn, run, result, None if retry_batch else batch_id)
        if retry_batch:
            raise
        return result


def main():
    from ltc_finalization import CACHE_COMMANDS, COMMANDS, run_command, target_tip

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.environ.get('LTC_DB', str(ROOT / '.letthemcook' / 'registry.sqlite3')))
    commands = parser.add_subparsers(dest='command', required=True)
    send = commands.add_parser('send')
    send.add_argument('run_id', type=int)
    send.add_argument('message')
    for command in ('close', 'check', 'cleanup'):
        subparser = commands.add_parser(command)
        subparser.add_argument('run_id', type=int)
        if command == 'cleanup':
            subparser.add_argument('--discard-changes', action='store_true',
                                   help='Discard unlanded work only after the user explicitly approves this worktree')
        elif command == 'check':
            subparser.add_argument('--target', help='Exact local branch ref to check')
    for command in COMMANDS:
        subparser = commands.add_parser(command)
        subparser.add_argument('run_id', type=int)
        if command == 'authorize':
            subparser.add_argument('--report-id', type=int, required=True)
            subparser.add_argument('--supersedes', type=int)
            for option in ('approval', 'source-tree', 'target', 'target-before'):
                subparser.add_argument('--' + option, required=True)
        elif command == 'finalize':
            for option in ('source-commit', 'target-after'):
                subparser.add_argument('--' + option, required=True)
        elif command == 'cache-seal':
            subparser.add_argument('--recipe', required=True)
        elif command == 'cache-use':
            subparser.add_argument('--approval', required=True)
            subparser.add_argument('argv', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command in COMMANDS:
        if args.command in CACHE_COMMANDS:
            if args.command == 'cache-seal' and not 0 < len(args.recipe.strip()) <= 2048:
                raise ValueError('Provide the reproducibility recipe for the managed cache')
            if args.command == 'cache-use':
                args.approval = args.approval.strip()
                if not 0 < len(args.approval) <= 2048:
                    raise ValueError('Provide the explicit task-level dependency approval reference')
                if args.argv[:1] == ['--']:
                    args.argv = args.argv[1:]
                if not args.argv:
                    raise ValueError('Provide the authorized dependency command')
        result, code = run_command(Path(args.db).expanduser().resolve(), args)
        print(json.dumps(result, ensure_ascii=False))
        return code
    with closing(open_registry(args.db, write=args.command in ('close', 'cleanup'))) as conn:
        if args.command in ('close', 'cleanup'):
            result = perform(conn, args.run_id, args.command, discard=getattr(args, 'discard_changes', False))
            print(json.dumps(result, ensure_ascii=False))
            return int(result['state'] == 'refused')
        run = get_run(conn, args.run_id)
        member = member_for_run(conn, run)
        if args.command == 'send':
            if not args.message.strip():
                raise ValueError('Message must not be empty')
            if checked_terminal(run, run['token'])['state'] != 'live':
                raise ValueError('Cook terminal is not live')
            hc_action(run, 'send', args.message)
        else:
            if not is_closed(conn, run['id']):
                checked_terminal(run, run['token'])
            checkout = member['path'] if member else run['project_path']
            if args.target is not None:
                checkout = select_checkout(conn, run)
                target_tip(checkout, args.target)
            report = inspect(checkout, run['worktree'], run['base'], target=args.target)
            if args.target is not None:
                report.update(run_id=run['id'], task_id=run['task_id'], target=args.target,
                              target_commit=report['main_commit'])
            if member:
                report['member'] = member['name']
            print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except ERRORS as error:
        sys.exit(f'ltc-cook-control: {error}')
