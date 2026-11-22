"""Conservative evidence that a Cook worktree is safe to remove."""
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import time
from uuid import uuid4

WEEK = 7 * 24 * 60 * 60
ORIGIN_MARKER = 'ltc-worktree-origin'


def git(directory, *args, check=True):
    return subprocess.run(['git', '--no-optional-locks', '-C', str(directory), *args],
                          capture_output=True, check=check, timeout=30)


def git_dir(worktree):
    return Path(os.fsdecode(git(worktree, 'rev-parse', '--absolute-git-dir').stdout).rstrip('\n'))


def registered_worktrees(project):
    listed = git(project, 'worktree', 'list', '--porcelain', '-z').stdout.split(b'\0')
    return {Path(os.fsdecode(field[9:])) for field in listed if field.startswith(b'worktree ')}


def directory_identity(path):
    info = Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'Expected a real directory at {path}')
    return [str(path), info.st_dev, info.st_ino]


def project_identity(project):
    project = Path(project).resolve(strict=True)
    return directory_identity(git_dir(project))


def removal_evidence(report, admin, token, discarded):
    return {
        'project_admin': project_identity(report['project']),
        'worktree': directory_identity(report['worktree']),
        'admin': directory_identity(admin),
        'origin': token,
        'discarded': discarded,
    }


def path_is_absent(path):
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return True
    return False


def removal_verified(project, evidence):
    if project_identity(project) != evidence['project_admin']:
        raise ValueError('Project repository identity changed since cleanup preparation')
    worktree, admin = evidence['worktree'][0], evidence['admin'][0]
    tree_absent = path_is_absent(worktree)
    admin_absent = path_is_absent(admin)
    if not tree_absent and not admin_absent:
        # A retry must still pass all the ordinary cleanup checks.
        if directory_identity(worktree) != evidence['worktree'] or directory_identity(admin) != evidence['admin']:
            raise ValueError('Worktree or Git worktree identity changed since cleanup preparation')
        return False
    if tree_absent and admin_absent and Path(worktree) not in registered_worktrees(project):
        return True
    raise ValueError('Worktree removal is partial or the path was reused; inspect the recorded checkout')


def exclude_runtime(project, git_path):
    path = Path(project) / git_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+') as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        existing = file.read()
        if '/.letthemcook/' not in existing.splitlines():
            file.write(('\n' if existing and not existing.endswith('\n') else '') + '/.letthemcook/\n')


def record_creation(conn, run_id, worktree, *, operation=None, admin=None):
    token = operation or uuid4().hex
    path = (admin or git_dir(worktree)) / ORIGIN_MARKER
    try:
        with path.open('x') as marker:
            marker.write(token)
    except FileExistsError:
        if operation is None or path.is_symlink() or path.read_text() != operation:
            raise ValueError('Worktree origin marker has a different identity')
    conn.execute('''CREATE TABLE IF NOT EXISTS worktree_origins (
        run_id INTEGER PRIMARY KEY REFERENCES cook_runs(id), created_at INTEGER NOT NULL,
        token TEXT NOT NULL)''')
    # Record only after Git has created the checkout and its identity marker.
    conn.execute('INSERT INTO worktree_origins VALUES (?,?,?)', (run_id, time.time_ns(), token))


def verify_retention(worktree, origin, latest_run_at, now_ns):
    admin = git_dir(worktree)
    try:
        marker = (admin / ORIGIN_MARKER).read_text() if origin else None
    except FileNotFoundError:
        marker = None
    if (not origin or marker != origin['token'] or not isinstance(origin['created_at'], int)
            or not 0 < origin['created_at'] <= now_ns):
        raise ValueError('Worktree creation time or identity is unverified')
    cutoff = now_ns - WEEK * 10**9
    if origin['created_at'] > cutoff:
        raise ValueError('Worktree is younger than 7 days')
    if latest_run_at is None or latest_run_at > cutoff:
        raise ValueError('Worktree has a recent or unverified Cook launch')
    # Include directories to catch recent deletions. Do not follow links.
    # Git administrative files catch ref and index activity outside the tree.
    pending = [Path(worktree), admin]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if max(info.st_mtime_ns, info.st_ctime_ns) > cutoff:
            raise ValueError('Worktree has filesystem activity within the last 7 days')
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                pending.extend(Path(entry.path) for entry in entries)
    return admin


def inspect(project_path, worktree_path, base):
    project = Path(project_path).resolve(strict=True)
    recorded = Path(worktree_path)
    worktree = recorded.resolve(strict=True)
    if recorded != worktree:
        raise ValueError('Recorded worktree path is redirected')
    if project == worktree or not worktree.is_dir():
        raise ValueError('Invalid worktree: refusing to remove the project checkout')
    registered = {path.resolve() for path in registered_worktrees(project)}
    if worktree not in registered:
        raise ValueError('Worktree is not registered to this project')
    top = os.fsdecode(git(worktree, 'rev-parse', '--show-toplevel').stdout).strip()
    if Path(top).resolve() != worktree:
        raise ValueError('Worktree is not its own Git root')
    remote = git(project, 'symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD', check=False)
    if remote.returncode == 0:
        remote_name = os.fsdecode(remote.stdout).strip()
        if not remote_name.startswith('origin/'):
            raise ValueError('Cannot determine the main branch')
        branch = remote_name[len('origin/'):]
        if git(project, 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch, check=False).returncode:
            raise ValueError('The origin default branch has no matching local branch')
    else:
        candidates = [name for name in ('main', 'master') if git(project, 'show-ref', '--verify', '--quiet', 'refs/heads/' + name, check=False).returncode == 0]
        if len(candidates) != 1:
            raise ValueError('Cannot determine main branch unambiguously (origin/HEAD or exactly one of main/master required)')
        branch = candidates[0]
    ref = 'refs/heads/' + branch
    head = os.fsdecode(git(worktree, 'rev-parse', '--verify', 'HEAD^{commit}').stdout).strip()
    main_head = os.fsdecode(git(project, 'rev-parse', '--verify', ref + '^{commit}').stdout).strip()
    base = os.fsdecode(git(project, 'rev-parse', '--verify', '--end-of-options', base + '^{commit}').stdout).strip()
    dirty = git(worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching').stdout
    entries = dirty.split(b'\0')
    paths = [os.fsdecode(x) for x in entries if x]
    ancestry = git(project, 'merge-base', '--is-ancestor', head, main_head, check=False)
    if ancestry.returncode not in (0, 1):
        raise ValueError('Could not verify commit ancestry')
    base_ancestry = git(project, 'merge-base', '--is-ancestor', base, head, check=False)
    if base_ancestry.returncode not in (0, 1):
        raise ValueError('Could not verify worktree base')
    changed = git(project, 'diff', '--no-renames', '--name-only', '-z', base, head, '--').stdout.split(b'\0')
    changed = [x for x in changed if x]
    # Compare all changed paths against the target tree; avoids treating reverted
    # commits as landed. A later unrelated change to the same file blocks cleanup.
    same = True
    for raw in changed:
        path = os.fsdecode(raw)
        result = git(project, '--literal-pathspecs', 'diff', '--quiet', head, main_head, '--', path, check=False)
        if result.returncode not in (0, 1):
            raise ValueError('Could not compare changes with the main branch')
        if result.returncode == 1:
            same = False
            break
    return {'project': str(project), 'worktree': str(worktree), 'branch': branch,
            'main_commit': main_head, 'worktree_commit': head, 'base_commit': base,
            'dirty': bool(dirty), 'dirty_entries': paths[:30], 'dirty_entries_truncated': len(paths) > 30,
            'commit_on_main': ancestry.returncode == 0, 'base_in_history': base_ancestry.returncode == 0,
            'changed_paths_match_main': same,
            'safe_to_remove': not dirty and ancestry.returncode == 0 and base_ancestry.returncode == 0 and same}


def verify_resume_origin(conn, run, worktree, *, required):
    """Check the creation marker when the run lineage has creation evidence."""
    origins_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worktree_origins'").fetchone()
    columns = {row[1] for row in conn.execute('PRAGMA table_info(cook_runs)')}
    origins = conn.execute('''WITH RECURSIVE lineage(id, parent) AS (
        SELECT id, resumed_from FROM cook_runs WHERE id=?
        UNION
        SELECT r.id, r.resumed_from FROM cook_runs r JOIN lineage l ON l.parent=r.id
        WHERE r.task_id=? AND r.project_id=? AND r.worktree=?
    ) SELECT o.token FROM worktree_origins o JOIN lineage l ON o.run_id=l.id''',
                           (run['id'], run['task_id'], run['project_id'], run['worktree'])).fetchall() \
        if origins_table and 'resumed_from' in columns else []
    if not origins:
        if required:
            raise ValueError('Worktree creation identity is unknown; cannot change profile')
        return None
    try:
        marker = (git_dir(worktree) / ORIGIN_MARKER).read_text()
    except FileNotFoundError:
        marker = None
    if len(origins) != 1 or marker != origins[0][0]:
        raise ValueError('Worktree creation identity is unverified; cannot resume')
    return True
