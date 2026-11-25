#!/usr/bin/env python3
"""Verify the assigned terminal and start its Cook under the registry guard."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import subprocess
import sys

from ltc_endpoint import chef_binding, verify_live_binding
from ltc_launch import (Conflict, Launch, checked_write, fingerprint, lookup, matches,
                        measured_run, terminal_receipt, verify_scope)
from ltc_message_binding import verify_process_origin
from ltc_status import terminal_env
from ltc_usage_provenance import cook_command, enabled
from ltc_worktree import directory_identity, git_dir, project_identity
import ltc_space_migration as migration


@contextmanager
def start_attempt(conn, run, saved, address):
    latest, active = checked_write(conn, run, saved)
    if (latest['terminal'] not in (None, address) or active['ack_at']
            or conn.execute('SELECT 1 FROM cook_start_claims WHERE run_id=?', (run['id'],)).fetchone()):
        conn.rollback()
        raise Conflict('start_attempt_unavailable')
    conn.execute('''INSERT INTO cook_start_attempts(run_id,generation,delivery,terminal,state)
        VALUES (?,?,?,?,?)''', (run['id'], saved['generation'], saved['delivery'], address, 'preflight'))
    conn.commit()
    state = {'spawn_called': False, 'spawn_failed': False}
    try:
        yield state
    except BaseException:
        conn.rollback()
        if not state['spawn_called'] or state['spawn_failed']:
            try:
                latest, active = checked_write(conn, run, saved)
                if latest['terminal'] not in (None, address) or active['ack_at']:
                    raise Conflict('start_attempt_changed')
                conn.execute('''UPDATE cook_start_attempts SET state='refused_unstarted'
                    WHERE run_id=? AND generation=? AND delivery=? AND terminal=?
                    AND state IN ('preflight','spawning')''',
                             (run['id'], saved['generation'], saved['delivery'], address))
                conn.commit()
            except (OSError, ValueError, sqlite3.Error):
                conn.rollback()
        raise


def main():
    db = Path(sys.argv[1])
    run_id = int(sys.argv[2])
    delivery = sys.argv[3]
    binding_data = json.loads(sys.argv[4])
    binding = tuple(binding_data) if binding_data is not None else None
    command = sys.argv[5:]
    address = os.environ.get('HC_TERMINAL_ID')
    if not address or os.environ.get('HC_SOCKET') or not command:
        raise ValueError('Missing terminal identity or command')
    with sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA synchronous=FULL')
        row = conn.execute('SELECT * FROM cook_runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown run')
        run = dict(row)
        saved = lookup(conn, run_id)
        if (not saved or saved['delivery'] != delivery or not saved['terminal_intent_at']
                or saved['request_hash'] != fingerprint(command)):
            raise ValueError('Launch identity changed')
        token = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()[0]
        if run['hc_session'] != (os.environ.get('HC_SESSION') or 'default'):
            raise ValueError('Terminal session changed')
        terminal = json.loads(subprocess.run(['hc', 'get', address], env=terminal_env(run),
                                             capture_output=True, text=True, check=True, timeout=10).stdout)
        if (terminal.get('address') != address or terminal.get('state') != 'live'
                or not matches(terminal, run, saved, token)):
            raise ValueError('Terminal identity changed')
        if type(terminal.get('pid')) is not int or terminal['pid'] <= 1:
            raise ValueError('Terminal process identity is unavailable')
        verify_process_origin(terminal)
        with start_attempt(conn, run, saved, address) as attempt:
            project, _ = verify_scope(conn, run)
            launcher = Launch(conn, None, run, saved, project, token, binding[0] if binding else None,
                              measured_run(conn, run_id), binding=binding)
            discovered = launcher.discover()
            if discovered is None or discovered['address'] != address:
                raise ValueError('Terminal is not uniquely verified')
            if run['terminal'] not in (None, address):
                raise ValueError('Terminal receipt changed')
            if run['terminal'] is None:
                terminal_receipt(conn, run, saved, terminal, token, measured_run(conn, run_id))
                run = dict(conn.execute('SELECT * FROM cook_runs WHERE id=?', (run_id,)).fetchone())
            previous = None
            if run.get('resumed_from'):
                row = conn.execute('SELECT * FROM cook_runs WHERE id=?', (run['resumed_from'],)).fetchone()
                if row is None:
                    raise ValueError('Missing predecessor')
                previous = dict(row)
            migrating = previous is not None and previous['space'] != run['space']
            if migrating:
                migration.attach_mail(conn, db)

            def verify():
                latest, current = checked_write(conn, run, saved)
                project_now, status = verify_scope(conn, latest)
                if (project_now != project or status in ('done', 'cancelled')
                        or latest['terminal'] != address or current['delivery'] != delivery
                        or latest.get('resumed_from') != run.get('resumed_from')
                        or current['request_hash'] != fingerprint(command)):
                    raise Conflict('launch_scope_changed')
                saved_binding = conn.execute('SELECT binding FROM cook_start_bindings WHERE run_id=?',
                                             (run_id,)).fetchone()
                if not saved_binding or json.loads(saved_binding[0]) != binding_data:
                    raise Conflict('chef_binding_changed')
                if (project_identity(project) != json.loads(current['repository'])
                        or directory_identity(Path(run['worktree'])) != json.loads(current['git_tree'])
                        or directory_identity(git_dir(run['worktree'])) != json.loads(current['git_admin'])
                        or Path.cwd().resolve() != Path(run['worktree'])):
                    raise Conflict('worktree_identity_changed')
                launcher.verify_tree()
                if binding is not None:
                    if chef_binding(conn, run['project_id']) != binding:
                        raise Conflict('chef_binding_changed')
                    verify_live_binding(run['project_id'], binding)
                if previous is not None:
                    row = conn.execute('SELECT * FROM cook_runs WHERE id=?', (previous['id'],)).fetchone()
                    if row is None or row['space'] != previous['space']:
                        raise Conflict('migration_identity_changed')
                    from ltc_resume import verify_handoff
                    from ltc_workspace import member_for_run
                    predecessor = dict(conn.execute('''SELECT r.*, p.path AS project_path, p.space AS current_space,
                        t.status AS task_status, i.token FROM cook_runs r JOIN projects p ON p.id=r.project_id
                        JOIN tasks t ON t.id=r.task_id AND t.project_id=p.id
                        CROSS JOIN registry_identity i WHERE r.id=? AND i.id=1''', (previous['id'],)).fetchone())
                    verify_handoff(conn, predecessor, member_for_run(conn, predecessor),
                                   lookup(conn, previous['id']), successor_id=run_id, migrate_space=migrating)
                if migrating:
                    if binding is None or not migration.valid_edge(conn, dict(row), latest):
                        raise Conflict('migration_identity_changed')
                    migration.no_pending_reviews(conn, previous['id'])
                    migration.no_pending_removal(conn, previous['id'])
                    migration.require_review(conn, dict(row), binding)

            verify()
            conn.execute('INSERT INTO cook_start_claims(run_id, delivery) VALUES (?,?)', (run_id, delivery))
            changed = conn.execute("""UPDATE cook_start_attempts SET state='spawning'
                WHERE run_id=? AND generation=? AND delivery=? AND terminal=? AND state='preflight'""",
                                   (run_id, saved['generation'], delivery, address))
            if changed.rowcount != 1:
                raise Conflict('start_attempt_changed')
            conn.commit()
            verify()
            if enabled(run['harness']):
                command = cook_command(str(db), run['harness'], command)
            attempt['spawn_called'] = True
            try:
                # Replace this verified terminal process in place. The open
                # SQLite descriptors close on exec, so the recheck remains
                # guarded up to the atomic process replacement.
                os.execvpe(command[0], command, os.environ)
            except OSError:
                attempt['spawn_failed'] = True
                raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f'ltc-passive-start: {error}')
