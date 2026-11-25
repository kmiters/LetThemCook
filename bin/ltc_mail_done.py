"""Best-effort preflight for a fixed mailbox notice to a completed Cook turn."""
from pathlib import Path
import re
import shlex

from ltc_message_binding import cook_endpoint
from ltc_watch_core import CoreError, existing_core


HARNESS_APPS = {'codex': 'codex', 'claude': 'claude-code', 'pi': 'pi'}
COOK_NOTICE = ': ' + shlex.quote(
    'LetThemCook: masz pocztę. Odbierz i potwierdź wszystkie dostępne wiadomości przez ltc-mailbox z przypisanym rejestrem.'
)
SNAPSHOT_FIELDS = (
    'address', 'pid', 'created_ms', 'cwd', 'argv', 'labels', 'foreground',
    'state', 'status', 'status_ms', 'turn', 'rows', 'cols',
)


def verified_harness_process(conn, run, terminal, app):
    """Recognize legacy direct launches and verified passive-start execs."""
    argv = terminal.get('argv')
    foreground = terminal.get('foreground')
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str):
        return False
    if HARNESS_APPS.get(Path(argv[0]).name) == app:
        return foreground is None or (isinstance(foreground, dict) and foreground.get('pid') == terminal['pid'])
    if (len(argv) < 7 or not isinstance(foreground, dict) or foreground.get('pid') != terminal['pid']
            or not isinstance(foreground.get('argv'), list)):
        return False
    try:
        from ltc_launch import fingerprint
        wrapper = Path(__file__).resolve().with_name('ltc_passive_start.py')
        database = Path(conn.execute('PRAGMA database_list').fetchone()[2]).resolve(strict=True)
        launch = conn.execute('SELECT delivery, request_hash FROM cook_launches WHERE run_id=?',
                              (run['id'],)).fetchone()
        command = argv[6:]
        if (Path(argv[1]).resolve(strict=True) != wrapper or Path(argv[2]).resolve(strict=True) != database
                or argv[3] != str(run['id']) or not launch or argv[4] != launch[0]
                or fingerprint(command) != launch[1] or not command
                or HARNESS_APPS.get(Path(command[0]).name) != app):
            return False
        executable = Path(command[0]).resolve(strict=True)
        return any(isinstance(part, str) and Path(part).resolve() == executable
                   for part in foreground['argv'][:3])
    except (IndexError, OSError, TypeError, ValueError):
        return False


def same_terminal(expected, current):
    return bool(current and all(expected.get(key) == current.get(key) for key in SNAPSHOT_FIELDS))


def empty_composer(app, terminal, capture):
    """Accept only known empty layouts in a complete, current viewport."""
    text = capture.get('text')
    if capture.get('how') != 'screen' or capture.get('complete') is not True or not isinstance(text, str):
        return False
    lines = [line.strip() for line in text.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    if app == 'codex':
        return (len(lines) >= 4 and lines[-4] in ('›', '› Ask Codex to do anything')
                and lines[-3] == '' and ' · ' in lines[-2]
                and lines[-1].startswith('← for agents · ? for shortcuts'))

    cols = terminal.get('cols')
    if type(cols) is not int or not 40 <= cols <= 512:
        return False
    border = '─' * cols
    if app == 'claude-code':
        return (len(lines) >= 4 and lines[-4:-1] == [border, '❯', border]
                and lines[-1].startswith(('⏸ ', '⏵⏵ '))
                and ' · ? for shortcuts' in lines[-1])
    if app == 'pi':
        return (len(lines) >= 5 and lines[-5:-2] == [border, '', border]
                and lines[-2].startswith(('/', '~/'))
                and re.search(r'\b\d+(?:\.\d+)?%/\S+', lines[-1]) is not None)
    return False


def notify_cook(conn, address, session, expected, claim):
    """Recheck the registered endpoint around a screen read, then submit once."""
    status = expected.get('status') or {}
    app = status.get('app')
    state = status.get('state')
    if app not in HARNESS_APPS.values() or state not in ('idle', 'done'):
        return 'done_guard_unavailable'
    if (type(expected.get('pid')) is not int or expected['pid'] <= 1
            or type(expected.get('created_ms')) is not int or expected['created_ms'] <= 0
            or type(expected.get('status_ms')) is not int or type(expected.get('turn')) is not int):
        return 'endpoint_unverified'

    terminal = expected['address']
    try:
        with existing_core(session) as core:
            def bound_cook():
                return cook_endpoint(conn, int(address.split(':')[1]), context=(terminal, session),
                                     get_terminal=lambda _, target: core.get(target))

            def empty_viewport(record):
                capture = core.request('terminal.read', {'terminal': terminal, 'lines': 0})
                return empty_composer(app, record, capture)

            run, current = bound_cook()
            harness = run.get('harness')
            if (state == 'done' or harness) and HARNESS_APPS.get(harness) != app:
                return 'endpoint_unverified'
            if not verified_harness_process(conn, run, current, app):
                return 'endpoint_unverified'
            if (current.get('cwd') != str(Path(run['worktree']).resolve())
                    or not same_terminal(expected, current)):
                return 'endpoint_unverified'
            if not empty_viewport(current):
                return 'composer_unverified'
            if not same_terminal(current, core.get(terminal)):
                return 'endpoint_changed'
            if not claim():
                return None
            if not empty_viewport(current):
                return 'composer_unverified'
            continued, latest = bound_cook()
            if continued != run or not same_terminal(current, latest):
                return 'endpoint_changed'
            params = {'terminal': terminal, 'text': COOK_NOTICE}
            if state == 'idle':
                params['if'] = 'idle'
            try:
                # Core 0.1.21 cannot bind done or a process instance to terminal.send.
                result = core.request('terminal.send', params, timeout=10)
            except CoreError as error:
                return 'guard_refused' if error.kind == 'status_mismatch' else 'send_uncertain'
            except (OSError, ValueError):
                return 'send_uncertain'
            if result.get('started') is not True or result.get('status') != state:
                return 'send_uncertain'
            return None
    except (OSError, ValueError):
        return 'endpoint_unverified'
