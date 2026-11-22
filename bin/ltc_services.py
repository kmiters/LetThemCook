"""Project service registration and reconciliation."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
import fcntl
import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from ltc_launch import task_lock
from ltc_registry import review_url
from ltc_service_board import BoardBackend, registry_identity
from ltc_service_http import PreviewGate, gate_probe
from ltc_service_interactive import validate_interactive
from ltc_service_runtime import (
    Endpoint, HOST, Owned, check_listener, http_ok, listeners, route_entries,
    tailnet_config, tailnet_node, verified_route,
)
from ltc_service_usage import UsageBackend
from ltc_workspace import (
    checked_member_path, git_paths, has_members_table, member_for_run, members_for, select_member,
)
from ltc_worktree import directory_identity, git, git_dir, registered_worktrees, verify_resume_origin


ERRORS = (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException)
RETRIES = 3
OPEN = {'todo', 'in_progress', 'blocked'}
REGISTRY_BACKENDS = {'board': BoardBackend, 'usage': UsageBackend}


def registry(path, *, readonly=False):
    conn = sqlite3.connect(path.as_uri() + ('?mode=ro' if readonly else '?mode=rwc'), uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def service_db(db):
    path = db.with_name(db.name + '.services.sqlite3')
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.getuid())):
        raise ValueError('Service registry must be an owned regular file')
    return path


def initialize(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS services (
        key TEXT PRIMARY KEY, spec TEXT NOT NULL, generation INTEGER NOT NULL, enabled INTEGER NOT NULL,
        healthy_spec TEXT, failed_generation INTEGER,
        observation TEXT, observed_at REAL)''')
    conn.execute("""CREATE TABLE IF NOT EXISTS branch_profiles (
        project INTEGER NOT NULL, member INTEGER NOT NULL, ref TEXT NOT NULL, profile TEXT NOT NULL,
        PRIMARY KEY(project, member, ref))""")
    conn.commit()


def private_runtime(db):
    path = db.with_name(db.name + '.services')
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Service runtime must be an owned private directory')
    return path


def tailnet_ports(settings):
    return [settings[transport] for transport in ('https_port', 'http_port') if transport in settings]


def endpoint_settings(data):
    port = data.get('port')
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('Service endpoint port must be between 1024 and 65535')
    seconds = data.setdefault('startup_seconds', 10)
    if type(seconds) is not int or not 1 <= seconds <= 60:
        raise ValueError('startup_seconds must be an integer from 1 to 60')


def tailnet_settings(data, *, kind='preview'):
    label = {'board': 'A board', 'usage': 'A dashboard', 'preview': 'A visual preview'}[kind]
    if not isinstance(data.get('tailnet'), str) or not data['tailnet'].strip():
        raise ValueError(f'{label} requires the approved Tailscale tailnet name')
    ports = tailnet_ports(data)
    if (not ports or not all(type(value) is int and 1024 <= value <= 65535 and value != data['port']
                             for value in ports)):
        raise ValueError(f'{label} requires dedicated Tailnet ports distinct from the loopback port')
    if len(set(ports)) != len(ports):
        raise ValueError('HTTP and HTTPS need different Tailnet ports')
    if kind in REGISTRY_BACKENDS or {'http_port', 'reviewer_logins', 'interactive'} & data.keys():
        reviewers = data.get('reviewer_logins')
        if (not isinstance(reviewers, list) or not reviewers
                or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._%+!&'=/-]+@[A-Za-z0-9.-]+", value)
                       for value in reviewers)
                or len(set(reviewers)) != len(reviewers)):
            raise ValueError('Provide explicit, unique Tailscale reviewer_logins')


def registry_service_spec(db, path, kind):
    data = json.loads(path.read_text())
    supported = {'port', 'tailnet', 'https_port', 'http_port', 'reviewer_logins', 'startup_seconds'}
    if not isinstance(data, dict) or set(data) - supported:
        raise ValueError(f'Invalid {kind} profile keys')
    endpoint_settings(data)
    tailnet_settings(data, kind=kind)
    if kind == 'usage' and len(data['reviewer_logins']) != 1:
        raise ValueError('Dashboard requires exactly one approved Tailscale login')
    return {'kind': kind, 'project': None, 'path': str(db),
            'identity': registry_identity(db), 'profile': data}


def profile(path, *, preview):
    data = json.loads(path.read_text())
    supported = {'argv', 'port', 'health', 'fonts', 'startup_seconds',
                 'tailnet', 'https_port', 'http_port', 'reviewer_logins', 'interactive'}
    if not isinstance(data, dict) or set(data) - supported:
        raise ValueError('Invalid service profile keys')
    argv = data.get('argv')
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or '\0' in arg for arg in argv) or not argv[0]:
        raise ValueError('Service profile needs a nonempty argv array')
    if not any('{port}' in arg for arg in argv):
        raise ValueError('Service command must take the assigned {port}')
    endpoint_settings(data)
    fonts = data.setdefault('fonts', [])
    health = data.setdefault('health', '/')
    if not isinstance(fonts, list):
        raise ValueError('fonts must be an array of local URL paths')
    for url in [health, *fonts]:
        if (not isinstance(url, str) or not url.startswith('/') or url.startswith('//')
                or urlsplit(url).fragment or any(ord(char) < 33 or ord(char) > 126 for char in url)):
            raise ValueError('Health and font checks need local URL paths')
    if preview:
        tailnet_settings(data)
        if 'interactive' in data:
            validate_interactive(data['interactive'])
            if not data['interactive'].get('allow_http') and 'https_port' not in data:
                raise ValueError('Interactive previews require https_port or explicit interactive.allow_http')
    elif {'tailnet', 'https_port', 'http_port', 'reviewer_logins', 'interactive'} & data.keys():
        raise ValueError('Branch service profiles have a loopback endpoint')
    return data


def checkout(conn, project, member):
    row = conn.execute('SELECT path FROM projects WHERE id=?', (project,)).fetchone()
    if not row:
        raise ValueError('Unknown project')
    root = Path(row['path'])
    members = members_for(conn, project) if has_members_table(conn) else []
    if members:
        assigned = next((entry for entry in members if entry['id'] == member), None)
        if not assigned:
            raise ValueError('Select a registered project member')
        path = checked_member_path(assigned, root)
    elif member is None:
        path = root
    else:
        raise ValueError('Unknown project member')
    identity = git_paths(path)
    if not identity or identity[0] != path:
        raise ValueError('Registered checkout identity changed')
    return root, path, directory_identity(identity[1])


def task_state(conn, project, task):
    row = conn.execute('SELECT status FROM tasks WHERE project_id=? AND id=?', (project, task)).fetchone()
    return row['status'] if row else None


def preview_source(conn, project, task, run):
    if task_state(conn, project, task) not in OPEN:
        raise ValueError('The preview task is no longer open')
    row = conn.execute('''SELECT r.*, p.path AS project_path FROM cook_runs r
        JOIN projects p ON p.id=r.project_id WHERE r.id=? AND r.project_id=? AND r.task_id=?''',
                       (run, project, task)).fetchone()
    if row is None:
        raise ValueError('Run does not belong to the preview task')
    record = dict(row)
    member = member_for_run(conn, record)
    _, repo, common = checkout(conn, project, member['id'] if member else None)
    tree = Path(record['worktree'])
    if (tree == repo or tree.resolve(strict=True) != tree or git_paths(tree) != (tree, Path(common[0]))
            or tree not in registered_worktrees(repo)):
        raise ValueError('Run worktree does not match its registered repository')
    verify_resume_origin(conn, record, tree, required=False)
    return tree, [directory_identity(tree), directory_identity(git_dir(tree)), common]


def revision(path, ref):
    return git(path, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').stdout.decode().strip()


def preview_spec(conn, args):
    tree, identity = preview_source(conn, args.project, args.task, args.run)
    return f'task:{args.project}:{args.task}', {
        'kind': 'preview', 'project': args.project, 'task': args.task, 'run': args.run,
        'path': str(tree), 'identity': identity, 'profile': profile(args.profile, preview=True),
    }


def branch_service(conn, project, member, branch, commit, settings):
    _, repo, identity = checkout(conn, project, member)
    ref = f'refs/heads/{branch}'
    git(repo, 'check-ref-format', ref)
    current = revision(repo, ref)
    if current != commit:
        raise ValueError(f'Local {ref} is at {current}, expected the exact integrated revision')
    return f'branch:{project}:{member or 0}:{branch}', {
        'kind': 'branch', 'project': project, 'member': member, 'branch': branch,
        'path': str(repo), 'identity': identity, 'revision': commit, 'profile': settings,
    }


def selected_member(conn, project, member_name):
    member = select_member(conn, project, member_name) if has_members_table(conn) else None
    if member_name and member is None:
        raise ValueError('Unknown project member')
    return member


def branch_spec(conn, args):
    settings = profile(args.profile, preview=False)
    member = selected_member(conn, args.project, args.member)
    return branch_service(conn, args.project, member, args.branch, args.revision, settings)


def configure_branch(source, db, project, member, branch, settings):
    _, repo, _ = checkout(source, project, member)
    ref = f'refs/heads/{branch}'
    git(repo, 'check-ref-format', ref)
    revision(repo, ref)
    path = service_db(db)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    with closing(registry(service_db(db))) as store:
        initialize(store)
        with store:
            store.execute("""INSERT INTO branch_profiles VALUES (?,?,?,?)
                ON CONFLICT(project,member,ref) DO UPDATE SET profile=excluded.profile""",
                          (project, member or 0, ref, json.dumps(settings)))


def deploy_integrated_branch(source, db, run, ref, integrated, current_tip):
    """Queue only an opted-in deployment for a verified, current target."""
    path = service_db(db)
    if not path.exists() or integrated != current_tip:
        return
    with closing(registry(path)) as store:
        if not store.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='branch_profiles'").fetchone():
            return
        member = run.get('member_id')
        row = store.execute("SELECT profile FROM branch_profiles WHERE project=? AND member=? AND ref=?",
                            (run['project_id'], member or 0, ref)).fetchone()
        if row is not None:
            key, spec = branch_service(source, run['project_id'], member, ref[len('refs/heads/'):],
                                       integrated, json.loads(row['profile']))
            queue(store, key, spec)


def preview_withdrawn(db, project, task, *, request=False):
    """Check the exact generation receipt under the caller's task lock for removal."""
    path = service_db(db)
    if not path.exists():
        return
    key = f'task:{project}:{task}'
    with closing(registry(path, readonly=not request)) as store, store:
        row = store.execute("SELECT enabled, generation, observation FROM services WHERE key=?", (key,)).fetchone()
        if row is None:
            return
        observed = json.loads(row['observation']) if row['observation'] else {}
        if (not row['enabled'] and observed.get('generation') == row['generation']
                and observed.get('state') == 'stopped'):
            return
        if request and row['enabled']:
            store.execute("UPDATE services SET enabled=0, generation=generation+1 WHERE key=?", (key,))
    raise ValueError('Project preview withdrawal is pending; wait for stopped and retry cleanup')


def queue(conn, key, spec, *, retry=False):
    conn.execute('BEGIN IMMEDIATE')
    try:
        for row in conn.execute('SELECT key, spec FROM services WHERE enabled=1'):
            previous_spec = json.loads(row['spec'])
            previous = previous_spec['profile']
            current = spec['profile']
            if row['key'] == key:
                if not retry and json.loads(row['spec']) == spec:
                    conn.commit()
                    return
                if spec['kind'] == 'branch' and previous['port'] != current['port']:
                    raise ValueError('Stop the branch service before changing its endpoint port')
                continue
            if previous['port'] == current['port']:
                raise ValueError(f"Local endpoint conflicts with {row['key']}")
            if set(tailnet_ports(current)).intersection(tailnet_ports(previous)):
                raise ValueError(f"Tailnet port conflicts with {row['key']}")
            if REGISTRY_BACKENDS.keys() & {spec['kind'], previous_spec['kind']} and (
                    current['port'] in tailnet_ports(previous) or previous['port'] in tailnet_ports(current)):
                raise ValueError(f"Local and Tailnet ports conflict with {row['key']}")
        conn.execute('''INSERT INTO services (key, spec, generation, enabled) VALUES (?, ?, 1, 1)
            ON CONFLICT(key) DO UPDATE SET spec=excluded.spec, generation=services.generation+1, enabled=1''',
                     (key, json.dumps(spec)))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def fresh_observation(row, observation):
    # Safe for consumers reading after the manager exits or a request supersedes the record.
    return (row['observed_at'] is not None and 0 <= time.time() - row['observed_at'] <= 30
            and observation.get('generation') == row['generation'])


def status_rows(conn):
    for row in conn.execute('SELECT * FROM services ORDER BY key'):
        spec = json.loads(row['spec'])
        observation = json.loads(row['observation']) if row['observation'] else {}
        if fresh_observation(row, observation):
            result = dict(observation)
        else:
            state = 'pending' if row['enabled'] else 'stopping'
            if not row['enabled'] and observation.get('state') == 'stopped' and observation.get('generation') == row['generation']:
                state = 'stopped'
            result = {'state': state, 'url': None}
        result.update(key=row['key'], enabled=bool(row['enabled']), kind=spec['kind'], project=spec['project'],
                      observed_at=row['observed_at'])
        for name in ('task', 'run', 'member', 'branch'):
            if name in spec:
                result[name] = spec[name]
        result['target_revision'] = spec.get('revision')
        yield result


def managed_registry_links(db, kind):
    """Read fresh links for a registry-scoped service."""
    try:
        path = service_db(db)
        if not path.is_file():
            return None, None
        with closing(registry(path, readonly=True)) as store:
            row = store.execute("SELECT * FROM services WHERE key=? AND enabled=1", (kind,)).fetchone()
        if not row or not row['observation']:
            return None, None
        observation = json.loads(row['observation'])
        if not fresh_observation(row, observation) or observation.get('state') not in ('ready', 'local_only'):
            return None, None
        spec = json.loads(row['spec'])
        if (spec['kind'] != kind or spec['project'] is not None or spec['path'] != str(db)
                or spec['identity'] != registry_identity(db)):
            return None, None
        local = observation.get('local_url')
        local_port = spec['profile'].get('port')
        if type(local_port) is not int or not 1024 <= local_port <= 65535 or local != f'http://{HOST}:{local_port}/':
            local = None
        url = observation.get('url')
        if observation['state'] != 'ready' or not review_url(url or ''):
            return None, local
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        if (re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net', host)
                and port and url == f'{parsed.scheme}://{host}:{port}/'
                and spec['profile'].get(f'{parsed.scheme}_port') == port):
            return url, local
        return None, local
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError, IndexError):
        return None, None


def managed_board_origin(db):
    return managed_registry_links(db, 'board')[0]


def project_observations(db, project, valid_runs):
    """Read only the observations Whatsup can show to this project."""
    allowed = ('kind', 'task', 'run', 'member', 'branch', 'state', 'url',
               'revision', 'target_revision', 'observed_at', 'interactive', 'notice')
    try:
        path = service_db(db)
        if not path.exists():
            return []
        with closing(registry(path, readonly=True)) as store:
            result = []
            for entry in status_rows(store):
                if entry['project'] != project:
                    continue
                if entry['kind'] == 'preview' and valid_runs.get(entry['task']) != entry['run']:
                    continue
                if entry['kind'] == 'branch' and not entry['enabled']:
                    continue
                summary = {key: entry[key] for key in allowed if key in entry}
                if not review_url(summary.get('url') or ''):
                    summary['url'] = None
                result.append(summary)
            return result
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError):
        return []


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:24]


@dataclass
class Backend:
    spec: dict
    worker: Owned
    port: int
    paths: list
    revision: str
    dirty: bool
    snapshot: object = None

    def probe(self):
        if not self.worker.alive():
            raise ValueError(f'Server exited; see {self.worker.log}')
        check_listener(self.worker, self.port)
        http_ok(HOST, self.port, self.paths, fonts=self.spec['profile']['fonts'])
        check_listener(self.worker, self.port)

    def close(self):
        self.worker.close()
        if self.snapshot:
            self.snapshot.cleanup()


class Service:
    def __init__(self):
        self.endpoint = None
        self.backend = None
        self.route = None
        self.session = None
        self.route_url = None
        self.https_eligible = None
        self.gate = None
        self.route_binding = None
        self.generation = None
        self.starts = 0
        self.route_starts = 0
        self.fallback_starts = 0

    def close_route(self):
        self.route_url = None
        self.session = None
        if self.route:
            self.route.close()
            self.route = None
        if self.gate:
            self.gate.close()
            self.gate = None
        self.route_binding = None

    def close(self):
        # Stop accepting traffic before unregistering any route.
        if self.endpoint:
            self.endpoint.switch(None)
        self.close_route()
        if self.endpoint:
            self.endpoint.close()
            self.endpoint = None
        if self.backend:
            self.backend.close()
            self.backend = None


class Manager:
    def __init__(self, source, store, runtime, lock, tailscale):
        self.source = source
        self.store = store
        self.runtime = runtime
        self.lock = lock
        self.tailscale = tailscale
        self.services = {}

    def start(self, spec):
        settings = spec['profile']
        tree = Path(spec['path'])
        snapshot = None
        if spec['kind'] == 'branch':
            _, checkout_path, identity = checkout(self.source, spec['project'], spec['member'])
            if checkout_path != tree or identity != spec['identity']:
                raise ValueError('Branch source checkout identity changed')
            snapshot = tempfile.TemporaryDirectory(prefix='deploy-', dir=self.runtime)
            (Path(snapshot.name) / '.ltc-service-snapshot').touch(exist_ok=False)
        worker = None
        try:
            if snapshot:
                tree = Path(snapshot.name) / 'checkout'
                # Avoid linked worktree writes and keep deploys independent from source ref changes.
                git(checkout_path, 'clone', '--no-hardlinks', '--no-checkout', '--local', '--', str(checkout_path), str(tree))
                git(tree, '-c', 'advice.detachedHead=false', 'checkout', '--detach', spec['revision'])
            head = revision(tree, 'HEAD')
            if snapshot and head != spec['revision']:
                raise ValueError('Detached deployment revision mismatch')
            dirty = not snapshot and bool(git(tree, 'status', '--porcelain').stdout)
            with closing(socket.socket()) as available:
                available.bind((HOST, 0))
                port = available.getsockname()[1]
            env = dict(os.environ, HOST=HOST, PORT=str(port), LTC_SERVICE_REVISION=head)
            argv = [arg.replace('{host}', HOST).replace('{port}', str(port)) for arg in settings['argv']]
            log = self.runtime / f'{digest(spec)}.server.log'
            worker = Owned(argv, tree, env, log, self.lock)
            paths = list(dict.fromkeys([settings['health'], '/', *settings['fonts']]))
            backend = Backend(spec, worker, port, paths, head, dirty, snapshot)
            deadline = time.monotonic() + settings['startup_seconds']
            while True:
                try:
                    backend.probe()
                    return backend
                except ERRORS as error:
                    if not worker.alive() or time.monotonic() >= deadline:
                        raise ValueError(f'Server failed readiness: {error}; see {log}') from error
                    time.sleep(0.15)
        except BaseException:
            if worker:
                worker.close()
            if snapshot:
                snapshot.cleanup()
            raise

    def activate(self, service, spec):
        candidate = self.start(spec)
        old = service.backend
        service.endpoint.switch(candidate)
        service.backend = candidate
        if old:
            old.close()

    def share(self, service, spec):
        settings = spec['profile']
        registry_backend = spec.get('kind') in REGISTRY_BACKENDS
        node = tailnet_node(self.tailscale, settings['tailnet'])
        service.https_eligible = node.has_https
        scheme = 'https' if node.has_https and 'https_port' in settings else 'http'
        if f'{scheme}_port' not in settings:
            raise ValueError('Tailscale HTTPS is not enabled for this MagicDNS name')
        port = settings[f'{scheme}_port']
        origin = f'{scheme}://{node.name}:{port}'
        reviewers = settings.get('reviewer_logins')
        interactive = None if registry_backend else settings.get('interactive')
        if scheme == 'http' and interactive and not interactive.get('allow_http'):
            raise ValueError('HTTPS unavailable and interactive HTTP is not authorized for this preview')
        if registry_backend and not reviewers:
            raise ValueError('Registry service requires verified reviewer logins')
        if (scheme == 'http' or interactive) and not reviewers:
            raise ValueError('Tailnet HTTP requires verified reviewer logins')
        if reviewers and (not node.native_tunnel or (scheme == 'http' and not node.address)):
            raise ValueError('Protected Serve needs a native Tailscale tunnel and a verified address for HTTP')
        if service.route and (not service.route.alive() or service.route_binding != origin):
            service.close_route()

        def verify():
            target = service.gate.target if service.gate else service.endpoint.port
            session = verified_route(tailnet_config(self.tailscale), node.name, port, target, scheme=scheme)
            if service.gate:
                gate_probe(node.name, node.address, port, tls=scheme == 'https')
            else:
                http_ok(node.name, port, service.backend.paths, fonts=settings['fonts'], tls=True)
            return session

        if service.route is None:
            if list(route_entries(tailnet_config(self.tailscale), port)):
                raise ValueError(f'Tailscale Serve or Funnel already uses port {port}')
            if (registry_backend or scheme == 'http') and any(number == port for _, _, number in listeners(f'-iTCP:{port}')):
                raise ValueError(f'Local TCP listener already uses Tailnet port {port}')
            if service.route_starts >= RETRIES:
                raise ValueError('Tailscale Serve retry limit reached; fix the issue and queue the service again')
            service.route_starts += 1
            endpoint = service.endpoint
            local_port = service.backend.port if registry_backend else endpoint.port
            target = f'http://{HOST}:{local_port}'
            if reviewers:
                options = {'interactive': interactive} if interactive else {}
                if registry_backend:
                    options['registry_backend'] = service.backend
                service.gate = endpoint = PreviewGate(origin, reviewers, local_port, **options)
                target = endpoint.target
            log = self.runtime / f'{digest(spec)}.serve.log'
            args = [self.tailscale, 'serve', f'--{scheme}={port}', target]
            # Keep the target socket reserved until the foreground Serve process exits.
            service.route = Owned(args, self.runtime, os.environ, log, self.lock, hold=(endpoint.fileno(),))
            service.route_binding = origin
            deadline = time.monotonic() + settings['startup_seconds']
            while True:
                try:
                    service.session = verify()
                    break
                except ERRORS as error:
                    if not service.route.alive() or time.monotonic() >= deadline:
                        # Avoid including a failed probe's internal proxy target in status.
                        raise ValueError(f'Tailscale Serve failed readiness: {error}; see {log}') from error
                    time.sleep(0.2)
        elif not service.route.alive() or verify() != service.session:
            raise ValueError('Tailscale Serve session changed')
        if not service.route.alive():
            raise ValueError('Tailscale Serve exited')
        service.route_starts = 0
        service.route_url = f'{origin}/'
        return service.route_url

    def reconcile_registry_service(self, row, service, spec, observation):
        kind = spec['kind']
        settings = spec['profile']
        db = Path(self.source.execute('PRAGMA database_list').fetchone()[2])
        if str(db) != spec['path'] or registry_identity(db) != spec['identity']:
            raise ValueError(f'{kind.capitalize()} registry identity changed; confirm it and queue the {kind} again')
        if service.generation != row['generation']:
            service.close()
            service.generation = row['generation']
            service.starts = service.route_starts = 0
        if service.backend:
            try:
                service.backend.probe()
            except ERRORS:
                service.close()
                raise
        else:
            if service.starts >= RETRIES:
                raise ValueError(f'{kind.capitalize()} retry limit reached; fix the issue and queue the {kind} again')
            port = settings['port']
            if any(number == port for _, _, number in listeners(f'-iTCP:{port}')):
                raise ValueError(f'Local TCP listener already uses {kind} port {port}')
            service.starts += 1
            log = self.runtime / f'{digest(spec)}.{kind}.log'
            service.backend = REGISTRY_BACKENDS[kind].start(spec, port, log, self.lock)
            deadline = time.monotonic() + settings['startup_seconds']
            while True:
                try:
                    service.backend.probe()
                    break
                except ERRORS as error:
                    if not service.backend.worker.alive() or time.monotonic() >= deadline:
                        raise ValueError(f'{kind.capitalize()} failed readiness: {error}; see {log}') from error
                    time.sleep(0.15)
        result = {**observation, 'state': 'ready', 'pid': service.backend.worker.process.pid,
                  'local_url': f'http://{HOST}:{service.backend.port}/'}
        try:
            result['url'] = self.share(service, spec)
        except ERRORS as error:
            service.close_route()
            result.update(state='local_only', problem=str(error))
        return result

    def reconcile(self, row, service):
        spec = json.loads(row['spec'])
        is_preview = spec['kind'] == 'preview'
        observation = {'generation': row['generation'], 'state': 'stopped', 'url': None}
        if not row['enabled'] or (is_preview and task_state(self.source, spec['project'], spec['task']) not in OPEN):
            service.close()
            if row['enabled']:
                with self.store:
                    self.store.execute('UPDATE services SET enabled=0 WHERE key=? AND generation=?',
                                       (row['key'], row['generation']))
            return observation

        if spec['kind'] in REGISTRY_BACKENDS:
            return self.reconcile_registry_service(row, service, spec, observation)
        if is_preview:
            tree, identity = preview_source(self.source, spec['project'], spec['task'], spec['run'])
            if [str(tree), identity] != [spec['path'], spec['identity']]:
                raise ValueError('Run worktree identity changed')
        else:
            _, path, identity = checkout(self.source, spec['project'], spec['member'])
            if [str(path), identity] != [spec['path'], spec['identity']]:
                raise ValueError('Branch source checkout identity changed')

        if service.generation != row['generation']:
            service.generation = row['generation']
            service.starts = service.route_starts = service.fallback_starts = 0
        if service.endpoint and service.endpoint.port != spec['profile']['port']:
            service.close()
        if service.endpoint is None:
            service.endpoint = Endpoint(spec['profile']['port'])

        problem = None
        if service.backend:
            try:
                service.backend.probe()
            except ERRORS as error:
                # Keep this generation's retry budget across repeated crashes.
                service.endpoint.switch(None)
                service.close_route()
                service.backend.close()
                service.backend = None
                problem = str(error)

        healthy = json.loads(row['healthy_spec']) if row['healthy_spec'] and not is_preview else None
        if service.backend is None and healthy and healthy != spec and service.fallback_starts < RETRIES:
            service.fallback_starts += 1
            try:
                self.activate(service, healthy)
            except ERRORS as error:
                problem = f'Last healthy revision failed to restart: {error}'
        needs_start = service.backend is None or service.backend.spec != spec
        rejected = row['failed_generation'] == row['generation']
        if needs_start and not rejected and service.starts < RETRIES:
            service.starts += 1
            try:
                if is_preview:
                    service.close_route()
                self.activate(service, spec)
                if not is_preview:
                    with self.store:
                        self.store.execute('UPDATE services SET healthy_spec=? WHERE key=? AND generation=?',
                                           (row['spec'], row['key'], row['generation']))
                problem = None
            except ERRORS as error:
                problem = str(error)
                if not is_preview and service.starts >= RETRIES:
                    with self.store:
                        self.store.execute('UPDATE services SET failed_generation=? WHERE key=? AND generation=?',
                                           (row['generation'], row['key'], row['generation']))
        if needs_start and rejected:
            problem = (row['observation'] and json.loads(row['observation']).get('problem')
                       or 'Requested deployment exhausted its retry budget')

        backend = service.backend
        if not backend:
            return {**observation, 'state': 'unavailable', 'problem': problem or 'Server retry limit reached'}
        local_url = f'http://{HOST}:{service.endpoint.port}/'
        result = {**observation, 'state': 'ready', 'url': local_url, 'local_url': local_url,
                  'revision': backend.revision, 'dirty': backend.dirty, 'pid': backend.worker.process.pid}
        if backend.spec != spec:
            if is_preview:
                service.close()
                return {**observation, 'state': 'unavailable', 'problem': problem or 'Preview update failed'}
            return {**result, 'state': 'degraded', 'problem': problem or 'Requested revision is not active'}
        if is_preview:
            result.update(source_revision=revision(tree, 'HEAD'),
                          source_dirty=bool(git(tree, 'status', '--porcelain').stdout))
            try:
                result['url'] = self.share(service, spec)
                if spec['profile'].get('interactive'):
                    result['interactive'] = True
                    if result['url'].startswith('http://'):
                        message = ('The profile selected HTTP.' if service.https_eligible
                                   else 'Tailscale HTTPS certificates are unavailable for this node.')
                        result['notice'] = message + ' Interactive HTTP uses the Tailnet tunnel.'
            except ERRORS as error:
                service.close_route()
                result.update(state='local_only', url=None, problem=str(error))
        return result

    def tick(self):
        db = Path(self.source.execute('PRAGMA database_list').fetchone()[2])
        for key, encoded in self.store.execute('SELECT key, spec FROM services ORDER BY enabled, key').fetchall():
            spec = json.loads(encoded)
            lock = task_lock(db, spec['task']) if spec['kind'] == 'preview' else nullcontext(True)
            with lock as held:
                if held is not None:
                    self.tick_service(key)

    def tick_service(self, key):
        row = self.store.execute('SELECT * FROM services WHERE key=?', (key,)).fetchone()
        if not row['enabled'] and key not in self.services and row['observation']:
            previous = json.loads(row['observation'])
            if previous.get('state') == 'stopped' and previous.get('generation') == row['generation']:
                return
        service = self.services.setdefault(key, Service())
        try:
            result = self.reconcile(row, service)
        except ERRORS as error:
            service.close()
            result = {'generation': row['generation'], 'state': 'unavailable', 'url': None, 'problem': str(error)}
        if result['state'] == 'stopped':
            self.services.pop(key, None)
        with self.store:
            self.store.execute('UPDATE services SET observation=?, observed_at=? WHERE key=? AND generation=?',
                               (json.dumps(result), time.time(), key, row['generation']))

    def close(self):
        for service in self.services.values():
            service.close()
        with self.store:
            self.store.execute('UPDATE services SET observed_at=NULL WHERE enabled=1')


def reap_snapshots(runtime):
    """Remove only marked scratch checkouts after the previous owners released the lock."""
    for snapshot in runtime.glob('deploy-*'):
        if snapshot.is_symlink() or not snapshot.is_dir():
            continue
        receipt = snapshot / '.ltc-service-snapshot'
        if not receipt.is_symlink() and receipt.is_file():
            shutil.rmtree(snapshot)


def locked(runtime):
    fd = os.open(runtime / 'manager.lock', os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(fd)
        raise ValueError('Service manager or its process cleanup is already running for this registry') from error
    return fd
