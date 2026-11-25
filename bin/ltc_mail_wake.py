"""Deliver content-free mailbox notices from the bound project watcher."""
import json
from pathlib import Path
import shlex
import subprocess
import time

from ltc_endpoint import chef_binding, verify_live_binding
from ltc_mail_done import COOK_NOTICE, HARNESS_APPS, notify_cook
from ltc_message_binding import INSTALLATION, cook_endpoint
from ltc_watch_core import CoreError


CHEF_NOTICE = ': ' + shlex.quote(
    'LetThemCook: masz pocztę. Odbierz i potwierdź wszystkie dostępne wiadomości przez mail_receive i mail_acknowledge.'
)


def target(conn, project_id, token, address, *, get_terminal=None):
    if address.startswith('cook:'):
        run_id = int(address.split(':')[1])
        scope = conn.execute('''SELECT 1 FROM cook_runs r JOIN tasks t
            ON t.id=r.task_id AND t.project_id=r.project_id
            WHERE r.id=? AND r.project_id=? AND instr(r.terminal, '/')=0
            AND t.status NOT IN ('done','cancelled')
            AND NOT EXISTS (SELECT 1 FROM cook_runs newer WHERE newer.id>r.id
                AND newer.project_id=r.project_id AND newer.worktree=r.worktree)''',
                             (run_id, project_id)).fetchone()
        if scope is None:
            return None
        run, terminal = cook_endpoint(conn, run_id, get_terminal=get_terminal)
        if run['token'] != token:
            return None
        return run['hc_session'], terminal, COOK_NOTICE

    binding = chef_binding(conn, project_id)
    root = Path(conn.execute('SELECT path FROM projects WHERE id=?', (project_id,)).fetchone()[0]).resolve(strict=True)
    if '/' in binding[0] or binding[3] != token or address != ('boss' if root == INSTALLATION else f'chef:{project_id}'):
        return None
    terminal = verify_live_binding(project_id, binding, get_terminal=get_terminal)
    cwd = terminal.get('cwd')
    if chef_binding(conn, project_id) != binding:
        return None
    if cwd is not None and (not isinstance(cwd, str) or Path(cwd).resolve() != root):
        return None
    return binding[1], terminal, CHEF_NOTICE


def wake_failure(error):
    """Distinguish a documented pre-input refusal from an uncertain outcome."""
    if isinstance(error, CoreError) and error.kind == 'status_mismatch':
        return 'guard_refused'
    if isinstance(error, subprocess.CalledProcessError):
        try:
            if json.loads(error.stderr or '').get('error', {}).get('kind') == 'status_mismatch':
                return 'guard_refused'
        except (ValueError, AttributeError, TypeError, RecursionError):
            pass
    return 'send_uncertain'


def attempt_notice(conn, address, recipient, call_hc, claim, *, send_notice=None):
    session, terminal, prompt = recipient
    status = terminal.get('status')
    state = status.get('state') if isinstance(status, dict) else None
    app = status.get('app') if isinstance(status, dict) else None
    if address.startswith('cook:') and (state == 'done' or (state == 'idle' and app in HARNESS_APPS.values())):
        return notify_cook(conn, address, session, terminal, claim)
    if state == 'done':
        return 'done_guard_unavailable'
    if state == 'working':
        return None
    if state != 'idle':
        return 'not_idle_or_unverified'
    if claim():
        try:
            if send_notice is None:
                call_hc(session, 'send', '--if', 'idle', terminal['address'], prompt, timeout=10)
            else:
                send_notice(session, terminal['address'], prompt)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return wake_failure(error)
    return None


def deliver(conn, broker, project_id, token, call_hc, *, clock=time.time, get_terminal=None, send_notice=None):
    outcomes = {}
    for batch in broker.wake_batches(project_id, token, int(clock())):
        address = batch['address']
        try:
            recipient = target(conn, project_id, token, address, get_terminal=get_terminal)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            recipient = None
        if recipient is None:
            outcomes[address] = 'endpoint_unverified'
            continue
        reservation = None

        def claim():
            nonlocal reservation
            reservation = broker.claim_wake(project_id, token, batch, int(clock()))
            return bool(reservation)

        reason = attempt_notice(conn, address, recipient, call_hc, claim, send_notice=send_notice)
        if reason:
            outcomes[address] = reason
        # The #124 broker returns a reservation tuple for compare-and-set backoff.
        if reason == 'guard_refused' and isinstance(reservation, tuple):
            broker.retry_refused_wake(reservation, int(clock()))
    return outcomes
