"""Deliver content-free mailbox notices from the bound project watcher."""
import json
from pathlib import Path
import subprocess
import time

from ltc_endpoint import chef_binding, verify_live_binding
from ltc_message_binding import INSTALLATION, cook_endpoint


COOK_NOTICE = 'LetThemCook: masz pocztę. Odbierz i potwierdź wszystkie dostępne wiadomości przez ltc-mailbox z przypisanym rejestrem.'
CHEF_NOTICE = 'LetThemCook: masz pocztę. Odbierz i potwierdź wszystkie dostępne wiadomości przez mail_receive i mail_acknowledge.'


def target(conn, project_id, token, address):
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
        run, terminal = cook_endpoint(conn, run_id)
        if run['token'] != token:
            return None
        return run['hc_session'], terminal, COOK_NOTICE

    binding = chef_binding(conn, project_id)
    root = Path(conn.execute('SELECT path FROM projects WHERE id=?', (project_id,)).fetchone()[0]).resolve(strict=True)
    if '/' in binding[0] or binding[3] != token or address != ('boss' if root == INSTALLATION else f'chef:{project_id}'):
        return None
    terminal = verify_live_binding(project_id, binding)
    cwd = terminal.get('cwd')
    if chef_binding(conn, project_id) != binding:
        return None
    if cwd is not None and (not isinstance(cwd, str) or Path(cwd).resolve() != root):
        return None
    return binding[1], terminal, CHEF_NOTICE


def deliver(conn, broker, project_id, token, call_hc, *, clock=time.time):
    for batch in broker.wake_batches(project_id, token, int(clock())):
        try:
            recipient = target(conn, project_id, token, batch['address'])
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            continue
        if recipient is None:
            continue
        session, terminal, prompt = recipient
        status = terminal.get('status')
        if not isinstance(status, dict) or status.get('state') != 'idle':
            continue
        claim = broker.claim_wake(project_id, token, batch, int(clock()))
        if claim is not None:
            try:
                # Herdr rechecks idle under its input gate after the draft wait.
                call_hc(session, 'send', '--if', 'idle', terminal['address'], prompt, timeout=10)
            except subprocess.CalledProcessError as error:
                # Only a definite pre-input refusal can shorten the reservation.
                try:
                    detail = json.loads(error.stderr or '')
                    kind = detail['error']['kind']
                except (ValueError, KeyError, TypeError, RecursionError):
                    continue
                if kind == 'status_mismatch':
                    broker.retry_refused_wake(claim, int(clock()))
            except (OSError, subprocess.SubprocessError):
                # A timeout can follow delivery. Keep the persisted backoff and retry unread mail.
                continue
