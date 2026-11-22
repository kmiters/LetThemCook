"""Registry identity and readiness checks for managed read-only services."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import os
from pathlib import Path
import sqlite3
import stat
import sys

from ltc_board import connect, database_key
from ltc_service_runtime import CHECK_TIMEOUT, HOST, Owned, check_listener, http_ok


def registry_identity(db):
    try:
        before = db.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_mode & 0o022:
            raise ValueError('Registry must be an owned regular file without shared write access')
        with closing(connect(db)) as conn:
            row = conn.execute('SELECT token FROM registry_identity WHERE id=1').fetchone()
        after = db.lstat()
    except (OSError, sqlite3.Error) as error:
        raise ValueError('Cannot verify the registry identity') from error
    identity = (before.st_dev, before.st_ino)
    if identity != (after.st_dev, after.st_ino) or not row or not isinstance(row[0], str) or not row[0]:
        raise ValueError('Cannot verify the registry identity')
    return hashlib.sha256(repr((*identity, row[0])).encode()).hexdigest()


@dataclass
class RegistryBackend:
    spec: dict
    worker: Owned
    port: int

    @property
    def db(self):
        return Path(self.spec['path'])

    def verify_registry(self):
        if registry_identity(self.db) != self.spec['identity']:
            kind = self.spec['kind']
            raise ValueError(f'{kind.capitalize()} registry identity changed; confirm it and queue the {kind} again')

    def verify_listener(self):
        check_listener(self.worker, self.port)

    def response_timeout(self, path):
        return CHECK_TIMEOUT

    def probe_health(self, header, identity, paths, *, fonts=()):
        self.verify_registry()
        self.verify_listener()
        with closing(http.client.HTTPConnection(HOST, self.port, timeout=CHECK_TIMEOUT)) as client:
            client.request('GET', '/health')
            with client.getresponse() as response:
                if response.status != 200 or response.headers.get_all(header) != [identity]:
                    raise ValueError('Health did not identify the selected registry')
                pid = int(response.read(32))
        if pid <= 0 or os.getpgid(pid) != self.worker.process.pid:
            raise ValueError('Health did not identify the owned process')
        http_ok(HOST, self.port, paths, fonts=fonts)
        self.verify_listener()
        self.verify_registry()

    def close(self):
        self.worker.close()


class BoardBackend(RegistryBackend):
    def probe(self):
        self.probe_health('X-LTC-Board', database_key(self.db), ['/'])

    @classmethod
    def start(cls, spec, port, log, lock):
        db = Path(spec['path'])
        launcher = Path(__file__).with_name('ltc-tasks')
        argv = [sys.executable, str(launcher), '--serve', '--db', str(db), '--port', str(port)]
        worker = Owned(argv, launcher.parent, os.environ, log, lock)
        return cls(spec, worker, port)
