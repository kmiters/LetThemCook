"""Inventory and remove explicitly sealed dependency caches."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

from ltc_worktree import directory_identity, path_is_absent

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def location(db, run):
    path = db.with_name(db.name + '.caches') / str(run['project_id']) / str(run['task_id']) / str(run['id'])
    worktree = Path(run['worktree'])
    if path.is_relative_to(worktree) or worktree.is_relative_to(path):
        raise ValueError('Managed cache must be outside the Cook worktree')
    return path


def read_cache(conn, run_id):
    return conn.execute('SELECT * FROM managed_caches WHERE run_id=?', (run_id,)).fetchone()


@contextmanager
def open_dir(name, parent=None):
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_parent(path, *, create_from=None):
    """Pin every ancestor without following a symlink."""
    fd = os.open(path.anchor, DIRECTORY)
    try:
        current = Path(path.anchor)
        for component in path.parts[1:-1]:
            if create_from is not None and current.is_relative_to(create_from):
                try:
                    os.mkdir(component, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(component, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            current /= component
        yield fd
    finally:
        os.close(fd)


def file_identity(fd, name, info):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as handle:
        if os.fstat(handle.fileno()) != info:
            raise ValueError('Managed cache file changed during inspection')
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
        if (after.st_ctime_ns, after.st_mtime_ns, after.st_size) != (
                info.st_ctime_ns, info.st_mtime_ns, info.st_size):
            raise ValueError('Managed cache file changed during inspection')
    return digest.hexdigest()


def walk(fd, parent, device, *, expected=None):
    """Yield an inventory, or delete only entries still matching that inventory."""
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        relative = parent / name
        if info.st_dev != device or info.st_uid != os.getuid():
            raise ValueError('Managed cache contains a foreign owner or filesystem')
        identity = [info.st_dev, info.st_ino, info.st_mode]
        directory = stat.S_ISDIR(info.st_mode)
        if not directory:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f'Managed cache contains a link or special file: {relative}')
            identity.append(file_identity(fd, name, info))
        if expected is None:
            yield str(relative), identity
        elif expected.get(str(relative)) != identity:
            raise ValueError('Managed cache changed during removal')
        if directory:
            with open_dir(name, fd) as child:
                if os.fstat(child) != info:
                    raise ValueError('Managed cache directory changed during inspection')
                yield from walk(child, relative, device, expected=expected)
        if expected is not None:
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if [current.st_dev, current.st_ino, current.st_mode] != identity[:3]:
                raise ValueError('Managed cache entry changed during removal')
            if directory:
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)


def verify_root(path, fd, identity):
    info = os.fstat(fd)
    if [str(path), info.st_dev, info.st_ino] != identity or info.st_uid != os.getuid():
        raise ValueError('Managed cache directory identity changed')


def record_use(conn, run_id, approval, argv):
    command_hash = hashlib.sha256(json.dumps(argv).encode()).hexdigest()
    with conn:
        cursor = conn.execute("""INSERT INTO managed_cache_uses(run_id,approval,command_hash) VALUES (?,?,?)
            ON CONFLICT(run_id,approval) DO UPDATE SET attempts=attempts+1,last_attempt_at=CURRENT_TIMESTAMP
            WHERE command_hash=excluded.command_hash""", (run_id, approval, command_hash))
        if not cursor.rowcount:
            raise ValueError('This dependency approval was recorded for a different command')


def manage(conn, db, run, command, fd, *, recipe=None, argv=None, approval=None):
    path = location(db, run)
    row = read_cache(conn, run['id'])
    if path.resolve() != path:
        raise ValueError('Managed cache path is redirected')
    if command == 'cache-create':
        if not row:
            with open_parent(path, create_from=db.parent) as parent:
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
                with open_dir(path.name, parent) as child:
                    info = os.fstat(child)
                with conn:
                    conn.execute('INSERT INTO managed_caches(run_id,identity) VALUES (?,?)',
                                 (run['id'], json.dumps([str(path), info.st_dev, info.st_ino])))
            row = read_cache(conn, run['id'])
        if directory_identity(path) != json.loads(row['identity']):
            raise ValueError('Managed cache directory identity changed')
    elif not row:
        raise ValueError('Create the managed cache first')
    elif row['manifest'] is not None:
        if command != 'cache-seal' or row['recipe'] != recipe:
            raise ValueError('Managed cache has been sealed')
        verify(row, path)
    elif command == 'cache-seal':
        identity = json.loads(row['identity'])
        with open_parent(path) as parent, open_dir(path.name, parent) as child:
            verify_root(path, child, identity)
            manifest = dict(walk(child, Path('.'), identity[1]))
        with conn:
            conn.execute("""UPDATE managed_caches SET manifest=?,recipe=?,sealed_at=CURRENT_TIMESTAMP
                            WHERE run_id=?""", (json.dumps(manifest), recipe, run['id']))
        row = read_cache(conn, run['id'])
    else:
        with open_parent(path) as parent, open_dir(path.name, parent) as child:
            verify_root(path, child, json.loads(row['identity']))
            record_use(conn, run['id'], approval, argv)
            subprocess.run(argv, check=True, pass_fds=(fd,), cwd=run['worktree'],
                           env=dict(os.environ, LTC_MANAGED_CACHE=str(path)))
    return {'cache': str(path), 'state': 'sealed' if row['manifest'] is not None else 'allocated'}


def verify(row, path, *, pending=False, delete=False):
    if path.resolve() != path:
        raise ValueError('Managed cache path is redirected')
    if not row:
        if not path_is_absent(path):
            raise ValueError('Unregistered directory occupies the managed cache path')
        return
    if row['manifest'] is None:
        raise ValueError('Managed cache requires a sealed inventory and recovery recipe')
    identity = json.loads(row['identity'])
    if identity[0] != str(path):
        raise ValueError('Managed cache path changed')
    if path_is_absent(path) and pending:
        return
    with open_parent(path) as parent, open_dir(path.name, parent) as child:
        verify_root(path, child, identity)
        current = dict(walk(child, Path('.'), identity[1]))
        recorded = json.loads(row['manifest'])
        # An interrupted deletion may leave a subset of the sealed entries.
        if (not pending and current.keys() != recorded.keys()) or any(
                recorded.get(name) != item for name, item in current.items()):
            raise ValueError('Managed cache differs from the sealed inventory')
        if delete:
            for _ in walk(child, Path('.'), identity[1], expected=recorded):
                pass
            if os.stat(path.name, dir_fd=parent, follow_symlinks=False) != os.fstat(child):
                raise ValueError('Managed cache directory changed during removal')
            os.rmdir(path.name, dir_fd=parent)
    if delete and (path.resolve() != path or not path_is_absent(path)):
        raise ValueError('Managed cache path changed after removal')
