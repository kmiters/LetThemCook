"""Scope-checked host operations for a Cook's private bridge channel."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from uuid import uuid4

from ltc_cook_control import get_run, is_closed, open_registry
from ltc_launch import lookup, matches
from ltc_message_binding import bind_cook
from ltc_message_broker import BrokerError, OPERATIONS, unique_object
from ltc_status import terminal_env
from ltc_workspace import member_for_run
from ltc_worktree import directory_identity, git_dir


BIN = Path(__file__).resolve().parent
REQUEST = re.compile(r'request-([a-f0-9]{32})')
LIMIT = 120000


def verified_run(db, delivery, worktree):
    address = os.environ.get('HC_TERMINAL_ID')
    session = os.environ.get('HC_SESSION') or 'default'
    if not address or os.environ.get('HC_SOCKET'):
        raise ValueError('Isolation requires an assigned Herdr terminal')
    with closing(open_registry(db, write=False)) as conn:
        row = conn.execute('SELECT run_id FROM cook_launches WHERE delivery=?', (delivery,)).fetchone()
        if not row:
            raise ValueError('Unknown isolated Cook delivery')
        run = get_run(conn, row[0])
        launch = lookup(conn, row[0])
        if is_closed(conn, run['id']):
            raise ValueError('Isolated Cook was already closed')
        member_for_run(conn, run)
    if (run['terminal'] not in (None, address) or run['hc_session'] != session
            or run['space'] != run['current_space'] or not launch['terminal_intent_at']
            or Path(run['worktree']) != worktree
            or directory_identity(worktree) != json.loads(launch['git_tree'])
            or directory_identity(git_dir(worktree)) != json.loads(launch['git_admin'])):
        raise ValueError('Isolated Cook binding does not match the launch receipt')
    data = json.loads(subprocess.check_output(['hc', 'get', address], text=True, timeout=5,
                                               env=terminal_env(run)))
    if data.get('address') != address or data.get('state') != 'live' or not matches(data, run, launch, run['token']):
        raise ValueError('Isolated Cook binding does not match the live Herdr terminal')
    return run


class CookBridge:
    def __init__(self, db, delivery, run, broker, worktree):
        self.db = db
        self.delivery = delivery
        self.run = run
        self.broker = broker
        self.worktree = worktree
        self.mailbox = None

    @classmethod
    def bind(cls, db, delivery, broker, worktree):
        return cls(db, delivery, verified_run(db, delivery, worktree), broker, worktree)

    def host_tool(self, tool, args):
        result = subprocess.run([sys.executable, str(BIN / tool), '--db', str(self.db), *args],
                                cwd=self.worktree, check=True, capture_output=True, text=True, timeout=15)
        return json.loads(result.stdout)

    def mail(self, request):
        if self.mailbox is None:
            generation = self.broker.generation(f'cook:{self.run["id"]}')
            self.mailbox = bind_cook(self.broker, self.db, self.run['id'], expected_generation=generation)
        return self.mailbox(request)

    def dispatch(self, request):
        if not isinstance(request, dict) or request.keys() != {'operation', 'arguments'}:
            raise BrokerError('invalid_request')
        operation, args = request['operation'], request['arguments']
        if not isinstance(operation, str) or not isinstance(args, dict):
            raise BrokerError('invalid_request')
        if operation == 'ack' and not args:
            receipt = self.host_tool('ltc-launch-ack', [self.delivery])
            # Activate the Cook's address as soon as acknowledgment succeeds.
            self.mail({'operation': 'pending'})
            return receipt
        if operation == 'report':
            keys = {'outcome', 'validation', 'review_url'}
            if args.keys() == keys and all(isinstance(v, str) and len(v) <= 4000 and '\x00' not in v
                                          for v in args.values()):
                return self.host_tool('ltc-report', [
                    '--' + key.replace('_', '-') + '=' + args[key] for key in sorted(keys)])
        if operation in OPERATIONS:
            required, optional = OPERATIONS[operation]
            if set(required) <= args.keys() <= set(required + optional):
                return self.mail({'operation': operation, **args})
        raise BrokerError('invalid_request')


def response_for(channel, name, bridge):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=channel)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT:
                return {'error': 'invalid_request'}
            raw = handle.read(LIMIT + 1)
        if len(raw) > LIMIT:
            return {'error': 'invalid_request'}
        request = json.loads(raw, object_pairs_hook=unique_object)
        return {'result': bridge.dispatch(request)}
    except BrokerError as error:
        return {'error': str(error)}
    except (UnicodeError, ValueError, RecursionError):
        return {'error': 'invalid_request'}
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        return {'error': 'host_operation_unavailable'}


def serve_one(channel, bridge):
    with os.scandir(channel) as entries:
        names = [entry.name for entry in entries if REQUEST.fullmatch(entry.name)
                 and not entry.is_dir(follow_symlinks=False)]
    if not names:
        return False
    name = min(names)
    key = REQUEST.fullmatch(name)[1]
    reply = response_for(channel, name, bridge)
    try:
        os.unlink(name, dir_fd=channel)
    except (FileNotFoundError, IsADirectoryError):
        return True
    temporary = 'host-' + uuid4().hex
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=channel)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as handle:
            json.dump(reply, handle, ensure_ascii=True)
        os.replace(temporary, 'response-' + key, src_dir_fd=channel, dst_dir_fd=channel)
    finally:
        try:
            os.unlink(temporary, dir_fd=channel)
        except FileNotFoundError:
            pass
    return True
