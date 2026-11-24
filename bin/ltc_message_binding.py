"""Trusted launcher adapters for project-bound Chef and Cook mailboxes."""
from contextlib import closing
import hmac
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from ltc_cook_control import HerdrCoreLockAccessDenied, checked_terminal, get_run, is_closed, open_registry
from ltc_endpoint import verify_callback
from ltc_message_broker import BrokerError, dispatch
from ltc_workspace import member_for_run

INSTALLATION = Path(__file__).resolve().parents[1]


def bind_mailbox(broker, registry, read_identity, expected_generation):
    identity = read_identity()
    address, project_id, task_id, registry_identity, endpoint = identity
    broker.bind_registry(registry_identity)
    credential = None
    if expected_generation is None:
        # The live binding is checked again at dispatch. A stable capability
        # preserves leases across shells and MCP restarts of the same endpoint.
        material = json.dumps(['ltc-local-mail-v1', address, project_id, task_id, endpoint]).encode()
        credential = hmac.digest(registry_identity.encode(), material, 'sha256').hex()
        expected_generation = broker.generation(address)
    session = broker.activate(address, project_id, task_id=task_id, credential=credential,
                              expected_generation=expected_generation)

    def call(request):
        if read_identity() != identity:
            raise BrokerError('endpoint_unavailable')
        credential = session['credential']
        result = dispatch(broker, credential, request)
        if request['operation'] == 'send':
            try:
                from ltc_watch import ensure_bound_watcher

                recipient_project = broker.delivery_project(credential, result['id'])
                if recipient_project is not None:
                    ensure_bound_watcher(registry, recipient_project)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                # The message has committed. A watcher outage must not turn send into a failure.
                pass
        return result

    return call


def verified(read):
    """Return one generic failure to the tool caller and avoid registry or Herdr details."""
    try:
        return read()
    except BrokerError:
        raise
    except HerdrCoreLockAccessDenied:
        raise BrokerError('herdr_core_lock_access_denied') from None
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError):
        raise BrokerError('endpoint_unavailable') from None


def parent_pid(pid):
    if sys.platform != 'darwin':
        parent = subprocess.check_output(['/bin/ps', '-p', str(pid), '-o', 'ppid='],
                                         text=True, timeout=2, stderr=subprocess.DEVNULL)
        return int(parent.strip())

    import ctypes

    # <sys/proc_info.h>: PROC_PIDT_SHORTBSDINFO (13) returns a pid,
    # ppid and fourteen more 32-bit words. Avoid the setuid /bin/ps,
    # which a macOS sandbox can forbid executing.
    info = (ctypes.c_uint32 * 16)()
    get_info = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidinfo
    get_info.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    get_info.restype = ctypes.c_int
    if get_info(pid, 13, 0, info, ctypes.sizeof(info)) != ctypes.sizeof(info) or info[0] != pid:
        raise OSError('Process ancestry is unavailable')
    return info[1]


def verify_process_origin(terminal):
    """When Herdr reports its process, require a kernel-observed ancestor."""
    owner = terminal.get('pid')
    if owner is None:  # Older Herdr reports omit the native process ID.
        return
    if type(owner) is not int or owner <= 1:
        raise ValueError('Invalid Herdr terminal process')
    process = os.getpid()
    for _ in range(32):
        if process == owner:
            return
        if process <= 1:
            break
        try:
            process = parent_pid(process)
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            raise BrokerError('terminal_origin_unavailable') from None
    raise BrokerError('terminal_origin_mismatch')


def bind_chef(broker, registry, project_id, checkout, *, expected_generation=None):
    root = Path(checkout).resolve(strict=True)

    def read():
        with closing(open_registry(registry, write=False)) as conn:
            project = conn.execute('SELECT path FROM projects WHERE id=?', (project_id,)).fetchone()
            if not project or Path(project['path']).resolve(strict=True) != root:
                raise ValueError('Project binding changed')
            binding, terminal_info = verify_callback(conn, project_id, os.environ.get('HC_TERMINAL_ID'),
                                                     with_terminal=True)
            terminal, session, space, token = binding
            if expected_generation is None:
                verify_process_origin(terminal_info)
            cwd = terminal_info.get('cwd')
            if cwd is not None and (not isinstance(cwd, str) or Path(cwd).resolve() != root):
                raise ValueError('Live Chef checkout changed')
            address = 'boss' if root == INSTALLATION else f'chef:{project_id}'
            return address, project_id, None, token, (terminal, session, space, terminal_info.get('created_ms'), str(root))

    return bind_mailbox(broker, registry, lambda: verified(read), expected_generation)


def bind_cook(broker, registry, run_id, *, expected_generation=None):
    def read():
        address = os.environ.get('HC_TERMINAL_ID')
        session = os.environ.get('HC_SESSION') or 'default'
        if not address or os.environ.get('HC_SOCKET'):
            raise ValueError('Missing Cook terminal context')
        with closing(open_registry(registry, write=False)) as conn:
            run, terminal = cook_endpoint(conn, run_id, context=(address, session))
            launch = run.get('launch') or {}
            if expected_generation is None:
                verify_process_origin(terminal)
            return f'cook:{run_id}', run['project_id'], run['task_id'], run['token'], (
                address, session, run['space'], run['claude_session_id'], launch.get('generation'),
                launch.get('delivery'), run['project_path'], run['worktree'], run.get('member_id'),
            )

    return bind_mailbox(broker, registry, lambda: verified(read), expected_generation)


def cook_endpoint(conn, run_id, *, context=None, get_terminal=None):
    """Verify a live Cook in the assigned registry, independently of the caller."""
    run = get_run(conn, run_id)
    if context is not None and context != (run['terminal'], run['hc_session']):
        raise ValueError('Cook binding changed')
    latest = conn.execute('''SELECT id FROM cook_runs WHERE terminal=? AND hc_session=?
        ORDER BY id DESC LIMIT 1''', (run['terminal'], run['hc_session'])).fetchone()
    launch = run.get('launch')
    if (not latest or latest['id'] != run_id or run['space'] != run['current_space']
            or (launch and launch['ack_at'] is None)
            or run['launch_state'] != 'started' or is_closed(conn, run_id)):
        raise ValueError('Cook binding changed')
    member_for_run(conn, run)
    status, terminal = checked_terminal(run, run['token'], with_terminal=True, get_terminal=get_terminal)
    if status['state'] != 'live':
        raise ValueError('Cook terminal is unavailable')
    return run, terminal
