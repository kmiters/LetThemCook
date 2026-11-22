"""Trusted launcher adapters for project-bound Chef and Cook mailboxes."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess

from ltc_cook_control import checked_terminal, get_run, is_closed, open_registry
from ltc_endpoint import verify_callback
from ltc_message_broker import BrokerError, dispatch
from ltc_workspace import member_for_run

INSTALLATION = Path(__file__).resolve().parents[1]


def bind_mailbox(broker, read_identity, expected_generation):
    identity = read_identity()
    address, project_id, task_id, registry_identity, _ = identity
    broker.bind_registry(registry_identity)
    session = broker.activate(address, project_id, task_id=task_id,
                              expected_generation=expected_generation)

    def call(request):
        if read_identity() != identity:
            raise BrokerError('endpoint_unavailable')
        return dispatch(broker, session['credential'], request)

    return call


def verified(read):
    """Return one generic failure to the tool caller and avoid registry or Herdr details."""
    try:
        return read()
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError):
        raise BrokerError('endpoint_unavailable') from None


def bind_chef(broker, registry, project_id, checkout, *, expected_generation):
    root = Path(checkout).resolve(strict=True)

    def read():
        with closing(open_registry(registry, write=False)) as conn:
            project = conn.execute('SELECT path FROM projects WHERE id=?', (project_id,)).fetchone()
            if not project or Path(project['path']).resolve(strict=True) != root:
                raise ValueError('Project binding changed')
            terminal, session, space, token = verify_callback(conn, project_id, os.environ.get('HC_TERMINAL_ID'))
            address = 'boss' if root == INSTALLATION else f'chef:{project_id}'
            return address, project_id, None, token, (terminal, session, space)

    return bind_mailbox(broker, lambda: verified(read), expected_generation)


def bind_cook(broker, registry, run_id, *, expected_generation):
    def read():
        address = os.environ.get('HC_TERMINAL_ID')
        session = os.environ.get('HC_SESSION') or 'default'
        if not address or os.environ.get('HC_SOCKET'):
            raise ValueError('Missing Cook terminal context')
        with closing(open_registry(registry, write=False)) as conn:
            run = get_run(conn, run_id)
            latest = conn.execute('''SELECT id FROM cook_runs WHERE terminal=? AND hc_session=?
                ORDER BY id DESC LIMIT 1''', (address, session)).fetchone()
            launch = run.get('launch') or {}
            if (not latest or latest['id'] != run_id or run['terminal'] != address
                    or run['hc_session'] != session or run['space'] != run['current_space']
                    or (launch and launch['ack_at'] is None)
                    or run['launch_state'] != 'started' or is_closed(conn, run_id)):
                raise ValueError('Cook binding changed')
            member_for_run(conn, run)
            if checked_terminal(run, run['token'])['state'] != 'live':
                raise ValueError('Cook terminal is unavailable')
            return f'cook:{run_id}', run['project_id'], run['task_id'], run['token'], (
                address, session, run['space'], run['claude_session_id'], launch.get('generation'),
                launch.get('delivery'), run['project_path'], run['worktree'], run.get('member_id'),
            )

    return bind_mailbox(broker, lambda: verified(read), expected_generation)
