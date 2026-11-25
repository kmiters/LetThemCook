"""Owned macOS login jobs and verified Chef conversation recovery."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile

from ltc_chef_policy import PRE_USER_RULES_VERSION, SESSION_ID, VERSION, tab_verified, terminal_birth
from ltc_supervisor import is_supervisor_tab

ROOT = Path(__file__).resolve().parent.parent
LAUNCHCTL = '/bin/launchctl'
HERDR_BUNDLE = 'dev.herdr.app'
BOOT_ID = re.compile(r'^[0-9]+\.[0-9]+$')


def command(argv, timeout=15, env=None):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL)


def labels(db):
    suffix = hashlib.sha256(os.fsencode(db)).hexdigest()[:16]
    return f'com.letthemcook.services.{suffix}', f'com.letthemcook.chefs.{suffix}'


def job(label, args, **settings):
    return {'Label': label, 'ProgramArguments': [sys.executable, *args],
            'RunAtLoad': True, 'WorkingDirectory': str(ROOT),
            'EnvironmentVariables': {'PATH': os.environ.get('PATH', os.defpath)}, **settings}


def service_job(db, tailscale=None):
    args = [str(ROOT / 'bin/ltc-services'), '--db', str(db), 'run']
    if tailscale:
        args.extend(['--tailscale', tailscale])
    return job(labels(db)[0], args, KeepAlive=True, ThrottleInterval=10)


def app_bundle(path=None):
    launcher = shutil.which('herdr-app')
    if path is None and launcher:
        binary = Path(launcher).resolve()
        path = next((parent for parent in binary.parents if parent.suffix == '.app'), None)
    if path is None:
        raise ValueError('Supply the installed Herdr bundle with --herdr-bundle')
    path = Path(path).expanduser().resolve(strict=True)
    if path.suffix != '.app':
        raise ValueError('Expected an installed Herdr application bundle')
    with (path / 'Contents/Info.plist').open('rb') as info:
        if plistlib.load(info).get('CFBundleIdentifier') != HERDR_BUNDLE:
            raise ValueError('The application bundle is not Herdr Desktop')
    return path


def chef_job(db, bundle):
    spec = job(labels(db)[1], [str(ROOT / 'bin/ltc-login'), '--db', str(db), 'tick', '--herdr-bundle',
                               str(bundle)], StartInterval=30, LimitLoadToSessionType='Aqua')
    spec['EnvironmentVariables']['HC_SESSION'] = os.environ.get('HC_SESSION') or 'default'
    # Preserve existing explicit opt-out without inheriting terminal state or agent overrides.
    if os.environ.get('LTC_USAGE_PROVENANCE') == '0':
        spec['EnvironmentVariables']['LTC_USAGE_PROVENANCE'] = '0'
    return spec


def file_matches(path, expected):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f'Existing LaunchAgent is not owned: {path}')
    saved = plistlib.loads(path.read_bytes())
    if not isinstance(saved, dict) or not isinstance(saved.get('EnvironmentVariables'), dict):
        raise ValueError(f'Existing LaunchAgent differs: {path}')
    environment = saved['EnvironmentVariables']
    prior_path = environment.get('PATH')
    equivalent = {**expected, 'EnvironmentVariables': {**expected['EnvironmentVariables'], 'PATH': prior_path}}
    if not isinstance(prior_path, str) or not prior_path or saved != equivalent:
        raise ValueError(f'Existing LaunchAgent differs: {path}')
    return True


def loaded(domain, path, spec):
    target = f"{domain}/{spec['Label']}"
    result = command([LAUNCHCTL, 'print', target])
    if result.returncode == 113 and f'Could not find service "{spec["Label"]}"' in result.stderr + result.stdout:
        return False
    if result.returncode:
        raise ValueError(f'Cannot inspect LaunchAgent {spec["Label"]} in {domain}')
    registered = re.search(r'^\s*path = (.+)$', result.stdout, re.M)
    args = re.search(r'^\s*arguments = \{\n(.*?)^\s*\}', result.stdout, re.M | re.S)
    if (not registered or registered[1].strip('"') != str(path) or not args
            or [line.strip() for line in args[1].splitlines()] != spec['ProgramArguments']):
        raise ValueError(f'Loaded LaunchAgent identity differs: {spec["Label"]}')
    return True


def create_plist(path, spec):
    with tempfile.NamedTemporaryFile(dir=path.parent) as output:
        plistlib.dump(spec, output)
        output.flush()
        os.fsync(output.fileno())
        try:
            os.link(output.name, path)
        except FileExistsError:
            file_matches(path, spec)
        else:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


def install(db, bundle=None):
    if sys.platform != 'darwin' or os.getuid() == 0:
        raise ValueError('Login recovery requires the signed-in, non-root macOS operator')
    directory = Path.home().resolve() / 'Library' / 'LaunchAgents'
    if directory.resolve() != directory:
        raise ValueError('LaunchAgents directory is redirected')
    jobs = [service_job(db, shutil.which('tailscale')), chef_job(db, app_bundle(bundle))]
    domain = f'gui/{os.getuid()}'
    if command([LAUNCHCTL, 'print', domain]).returncode:
        raise ValueError('The current user GUI launchd domain is unavailable')
    checks = []
    for spec in jobs:
        path = directory / (spec['Label'] + '.plist')
        saved = file_matches(path, spec)
        active = loaded(domain, path, spec)
        if active and not saved:
            raise ValueError(f'Loaded LaunchAgent has no matching owned file: {path}')
        checks.append((spec, path, saved, active))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('LaunchAgents directory is not owned or is writable by others')
    result = []
    for spec, path, saved, active in checks:
        if not saved:
            create_plist(path, spec)
        if not active:
            started = command([LAUNCHCTL, 'bootstrap', domain, str(path)])
            # A concurrent identical bootstrap or an interrupted prior request can be reconciled here.
            if not loaded(domain, path, spec):
                detail = (started.stderr or started.stdout).strip()
                raise ValueError(f'LaunchAgent {spec["Label"]} was not loaded. {detail}')
        result.append({'label': spec['Label'], 'plist': str(path), 'state': 'loaded'})
    return result


def tables(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS chef_login_sessions (
        project INTEGER PRIMARY KEY, space TEXT NOT NULL, hc_session TEXT NOT NULL, terminal TEXT NOT NULL,
        birth INTEGER NOT NULL, checkout TEXT NOT NULL, harness TEXT NOT NULL, native TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS chef_login_attempts (
        project INTEGER PRIMARY KEY, boot TEXT NOT NULL, state TEXT NOT NULL)''')


def record_session(conn, project, root, native):
    terminal = os.environ.get('HC_TERMINAL_ID')
    session = os.environ.get('HC_SESSION') or 'default'
    if not terminal or os.environ.get('HC_SOCKET') or not SESSION_ID.fullmatch(native):
        return
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chef_policy_receipts'").fetchone():
        return
    row = conn.execute('''SELECT r.space,r.created_ms,r.harness FROM chef_policy_receipts r
        JOIN projects p ON p.id=r.project_id AND p.space=r.space AND p.chef_harness=r.harness
        WHERE r.project_id=? AND r.hc_session=? AND r.terminal=? AND r.root=? AND r.version=?''',
                       (project, session, terminal, str(root), VERSION)).fetchone()
    if row is None:
        return
    at = tuple(row)
    proof = (project, at[0], session, terminal, at[1], str(root), at[2], native)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='chef_login_sessions'").fetchone():
        saved = conn.execute('SELECT * FROM chef_login_sessions WHERE project=?', (project,)).fetchone()
        if saved and tuple(saved) == proof:
            return
        if saved and saved['birth'] >= at[1]:
            return  # A late hook cannot supersede a newer or equally born terminal.
    if terminal_birth(terminal, root) != at[1]:
        return
    with conn:
        tables(conn)
        conn.execute('''INSERT INTO chef_login_sessions VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(project) DO UPDATE SET space=excluded.space,hc_session=excluded.hc_session,
            terminal=excluded.terminal,birth=excluded.birth,checkout=excluded.checkout,
            harness=excluded.harness,native=excluded.native WHERE excluded.birth>chef_login_sessions.birth''', proof)


def remember_attempt(db, project, boot, state):
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn, conn:
        tables(conn)
        conn.execute('''INSERT INTO chef_login_attempts VALUES (?,?,?)
            ON CONFLICT(project) DO UPDATE SET boot=excluded.boot,state=excluded.state
            WHERE chef_login_attempts.boot!=excluded.boot''', (project, boot, state))


def space_folder_warning(space, checkout):
    folder = space.get('folder')
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return 'Herdr Space has no usable saved folder'
    try:
        if Path(folder).resolve() == checkout:
            return None
    except (OSError, ValueError, RuntimeError):
        return 'Herdr Space has no usable saved folder'
    return 'Herdr Space saved folder differs from the registered Chef checkout'


def resume_at_login(db, project, space, boot):
    from ltc_endpoint import chef_binding
    from ltc_watch_core import get_terminal

    if not project['space'] or space.get('id') != project['space'] or space.get('machine') or os.environ.get('HC_SOCKET'):
        raise ValueError('Herdr Space does not match the pinned local Chef Space')
    path = Path(project['path']).resolve(strict=True)
    if not path.is_dir():
        raise ValueError('Project checkout is unavailable')
    if any(is_supervisor_tab(tab) for tab in space.get('tabs', [])):
        raise ValueError('Another Boss or Chef tab is present in this Space')
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        tables(conn)
        if conn.execute('SELECT 1 FROM chef_login_attempts WHERE project=? AND boot=?',
                        (project['id'], boot)).fetchone():
            raise ValueError('Chef already observed or recovery attempted this boot. Inspect Herdr before retrying')
        row = conn.execute('SELECT * FROM chef_login_sessions WHERE project=?', (project['id'],)).fetchone()
        if not row or not SESSION_ID.fullmatch(row['native']):
            raise ValueError('No verified native Chef conversation receipt for login recovery')
        if (row['space'], row['checkout'], row['harness'], row['hc_session']) != (
                project['space'], str(path), project['chef_harness'], os.environ.get('HC_SESSION') or 'default'):
            raise ValueError('Saved Chef conversation does not match this local Space, checkout, harness or session')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chef_policy_receipts'").fetchone():
            raise ValueError('No matching policy receipt for the saved Chef conversation')
        # The stopped session's receipt proves its identity. The new launcher
        # verifies current restrictions again before reopening the conversation.
        if not conn.execute('''SELECT 1 FROM chef_policy_receipts WHERE project_id=? AND space=?
            AND hc_session=? AND terminal=? AND created_ms=? AND root=? AND harness=? AND version IN (?,?)''',
                            (project['id'], row['space'], row['hc_session'], row['terminal'],
                             row['birth'], str(path), row['harness'], PRE_USER_RULES_VERSION, VERSION)).fetchone():
            raise ValueError('No matching policy receipt for the saved Chef conversation')
        try:
            binding = chef_binding(conn, project['id'])
        except ValueError:
            binding = None
        if binding and binding[:3] != (row['terminal'], row['hc_session'], row['space']):
            raise ValueError('Current Chef binding differs from the saved native conversation receipt')
        if any(row['terminal'] == terminal.get('terminal') for tab in space.get('tabs', [])
               for terminal in tab.get('terminals', [])):
            raise ValueError('Saved Chef terminal is still listed in the Space')
        if get_terminal(row['hc_session'], row['terminal']) is not None:
            raise ValueError('Previous Chef terminal is not verified absent in Herdr')
        # Commit before handing off to Desktop. An ambiguous response never triggers another tab request this boot.
        conn.execute('''INSERT INTO chef_login_attempts VALUES (?,?,'intent')
            ON CONFLICT(project) DO UPDATE SET boot=excluded.boot,state=excluded.state''', (project['id'], boot))
        return row['native']


def recover_watcher(db, project, space):
    """Restore the watcher for a verified binding, independent of its tab title."""
    from ltc_endpoint import chef_binding
    from ltc_watch import ensure_bound_watcher
    from ltc_watch_core import existing_core

    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
        binding = chef_binding(conn, project['id'])
    chef, session, space_id, _ = binding
    if space_id != space['id'] or session != (os.environ.get('HC_SESSION') or 'default'):
        raise ValueError('Chef watcher binding belongs to another Herdr session or Space')
    terminals = [terminal for tab in space.get('tabs', []) for terminal in tab.get('terminals', [])
                 if terminal.get('terminal') == chef]
    with existing_core(session) as core:
        if not tab_verified(db, project, {'terminals': terminals}, get_terminal=lambda _, address: core.get(address)):
            raise ValueError('Watcher recovery requires a verified Chef terminal in the registered Space')
        return ensure_bound_watcher(db, project['id'], expected_endpoint=binding[:3], core=core)['status']


def boot_id():
    output = command(['/usr/sbin/sysctl', '-n', 'kern.boottime']).stdout
    match = re.search(r'sec\s*=\s*(\d+),\s*usec\s*=\s*(\d+)', output)
    if not match:
        raise ValueError('Cannot verify macOS boot identity')
    return '.'.join(match.groups())


def recovery_status(db):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='login_recovery_status'").fetchone():
            row = conn.execute('SELECT details,changed_at FROM login_recovery_status WHERE id=1').fetchone()
            if row:
                return {**json.loads(row[0]), 'changed_at': row[1]}
    return {'state': 'unobserved'}


def record_status(db, result):
    previous = recovery_status(db)
    previous.pop('changed_at', None)
    if previous == result:
        return
    data = json.dumps(result, ensure_ascii=False, sort_keys=True)
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn, conn:
        conn.execute('CREATE TABLE IF NOT EXISTS login_recovery_status ('
                     'id INTEGER PRIMARY KEY CHECK(id=1), details TEXT, changed_at TEXT NOT NULL)')
        conn.execute("""INSERT INTO login_recovery_status VALUES (1,?,CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET details=excluded.details,changed_at=excluded.changed_at
            WHERE details != excluded.details""", (data,))


def first_desktop_check(db, boot):
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn, conn:
        conn.execute('CREATE TABLE IF NOT EXISTS login_desktop_attempt (id INTEGER PRIMARY KEY CHECK(id=1), boot TEXT)')
        checked = conn.execute('''INSERT INTO login_desktop_attempt VALUES (1,?)
            ON CONFLICT(id) DO UPDATE SET boot=excluded.boot WHERE boot!=excluded.boot''', (boot,))
        return checked.rowcount == 1


def tick(db, bundle):
    boot = boot_id()
    env = dict(os.environ)
    for name in ('HC_SOCKET', 'HC_TERMINAL_ID'):
        env.pop(name, None)
    desktop = command(['herdr-app', 'ls'], timeout=10, env=env)
    first = first_desktop_check(db, boot)
    if desktop.returncode:
        if first:
            launch = command(['/usr/bin/open', '-g', '-j', '-a', str(app_bundle(bundle))], env=env)
            if launch.returncode:
                raise ValueError('Herdr Desktop could not be opened. Check login and application permissions')
        return {'state': 'waiting_for_herdr'}
    result = command([sys.executable, str(ROOT / 'bin/ltc-chef'), '--db', str(db), '--login-recovery', boot],
                     timeout=110, env=env)
    if not result.stdout.strip():
        raise ValueError('Chef login reconciliation did not return project results')
    projects = json.loads(result.stdout)
    fields = ('project', 'space', 'status', 'error', 'action', 'warnings', 'watcher', 'watcher_error')
    return {'state': 'reconciled', 'projects': [
        {field: entry[field] for field in fields if field in entry} for entry in projects
    ]}
