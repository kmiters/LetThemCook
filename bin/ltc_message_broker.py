"""Durable agent mailboxes. Provisioning is reserved for trusted launcher code."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time


APPLICATION_ID = 0x4C54434D
VERSION = 1
LEASE_SECONDS = 120
WAKE_RETRY_SECONDS = 120
WAKE_REFUSAL_RETRY_SECONDS = 15
APPROVAL_SECONDS = 3600
MAX_BODY_BYTES = 16000
READY = '''m.recipient=? AND m.acknowledged_at IS NULL
    AND (m.lease_until IS NULL OR m.lease_until<=? OR m.lease_generation!=?)'''
ADDRESS = re.compile(r'(?:boss|chef:[1-9][0-9]{0,18}|cook:[1-9][0-9]{0,18})')
IDENTIFIER = re.compile(r'[a-zA-Z0-9_-]{1,80}')
TOKEN = re.compile(r'[a-f0-9]{64}')

WAKE_SCHEMA = """CREATE TABLE IF NOT EXISTS wake_attempts (
    recipient TEXT PRIMARY KEY REFERENCES principals(address),
    generation INTEGER NOT NULL, through_sequence INTEGER NOT NULL, retry_at INTEGER NOT NULL
)"""

SCHEMA = (
    """CREATE TABLE registry_binding (
        id INTEGER PRIMARY KEY CHECK(id=1), identity_hash TEXT NOT NULL
    )""",
    """CREATE TABLE principals (
        address TEXT PRIMARY KEY, project_id INTEGER NOT NULL, task_id INTEGER,
        generation INTEGER NOT NULL, credential_hash TEXT UNIQUE
    )""",
    """CREATE UNIQUE INDEX one_chef_per_project ON principals(project_id)
        WHERE task_id IS NULL""",
    """CREATE TABLE approvals (
        id TEXT PRIMARY KEY, sender TEXT NOT NULL REFERENCES principals(address),
        recipient TEXT NOT NULL REFERENCES principals(address),
        request_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
        expires INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE messages (
        sequence INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
        sender TEXT NOT NULL REFERENCES principals(address),
        recipient TEXT NOT NULL REFERENCES principals(address),
        request_key TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
        approval_id TEXT UNIQUE REFERENCES approvals(id),
        queued_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        lease_hash TEXT, lease_generation INTEGER, lease_until INTEGER,
        acknowledged_at INTEGER, UNIQUE(sender, request_key)
    )""",
    """CREATE INDEX pending_messages ON messages(recipient, sequence)
        WHERE acknowledged_at IS NULL""",
    """CREATE TABLE events (
        sequence INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL,
        actor TEXT REFERENCES principals(address), message_id TEXT REFERENCES messages(id),
        approval_id TEXT REFERENCES approvals(id)
    )""",
)

WAKE_BATCHES = """SELECT p.address, p.generation, max(m.sequence) AS through_sequence
    FROM principals p JOIN messages m ON m.recipient=p.address
    JOIN registry_binding r ON r.id=1
    LEFT JOIN wake_attempts w ON w.recipient=p.address AND w.generation=p.generation
    WHERE r.identity_hash=? AND p.project_id=? AND p.credential_hash IS NOT NULL
        AND m.acknowledged_at IS NULL
        AND (m.lease_until IS NULL OR m.lease_until<=? OR m.lease_generation!=p.generation)
        {recipient_filter}
    GROUP BY p.address
    HAVING w.retry_at IS NULL OR w.retry_at<=? OR min(m.sequence)>w.through_sequence"""


class BrokerError(ValueError):
    """A fixed error message safe to return to an agent."""


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def check(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise BrokerError('invalid_request')


def positive_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise BrokerError('invalid_identity')


def validate_message(recipient, request_key, kind, body):
    check(recipient, ADDRESS)
    check(request_key, IDENTIFIER)
    if kind not in ('information', 'change_request') or not isinstance(body, str):
        raise BrokerError('invalid_request')
    try:
        size = len(body.encode('utf-8'))
    except UnicodeError:
        raise BrokerError('invalid_request') from None
    if not 0 < size <= MAX_BODY_BYTES or not body.strip() or '\x00' in body:
        raise BrokerError('invalid_request')


def private(path, expected_type, forbidden):
    metadata = path.lstat()
    if (not expected_type(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & forbidden):
        raise BrokerError('unsafe_storage')


class Broker:
    def __init__(self, path):
        self.path = Path(path).absolute()

    def initialize(self):
        """Initialize a dedicated, private SQLite database; safe to repeat."""
        private(self.path.parent, stat.S_ISDIR, 0o077)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

        with self.transaction(initialize=True) as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    conn.execute(statement)
                conn.execute(f'PRAGMA application_id = {APPLICATION_ID}')
                conn.execute(f'PRAGMA user_version = {VERSION}')
            # Existing clients can keep sending and receiving through this additive upgrade.
            conn.execute(WAKE_SCHEMA)

    @contextmanager
    def transaction(self, *, initialize=False):
        private(self.path.parent, stat.S_ISDIR, 0o077)
        private(self.path, stat.S_ISREG, 0o077)
        if self.path.lstat().st_nlink != 1:
            raise BrokerError('unsafe_storage')
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA synchronous = FULL')
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                app = conn.execute('PRAGMA application_id').fetchone()[0]
                version = conn.execute('PRAGMA user_version').fetchone()[0]
                if (app, version) != (APPLICATION_ID, VERSION):
                    empty = (app, version) == (0, 0) and not conn.execute(
                        'SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
                    if not (initialize and empty):
                        raise BrokerError('unsupported_schema')
                yield conn

    @staticmethod
    def event(conn, now, kind, actor=None, message_id=None, approval_id=None):
        conn.execute('INSERT INTO events(at, kind, actor, message_id, approval_id) VALUES (?, ?, ?, ?, ?)',
                     (now, kind, actor, message_id, approval_id))

    def bind_registry(self, identity):
        """Pin numeric addresses to one verified registry for this database."""
        fingerprint = digest(identity)
        with self.transaction() as conn:
            conn.execute('INSERT OR IGNORE INTO registry_binding VALUES (1, ?)', (fingerprint,))
            saved = conn.execute('SELECT identity_hash FROM registry_binding WHERE id=1').fetchone()[0]
            if not secrets.compare_digest(saved, fingerprint):
                raise BrokerError('registry_conflict')

    def generation(self, address):
        """Trusted recovery lookup after an interrupted activation."""
        check(address, ADDRESS)
        with self.transaction() as conn:
            row = conn.execute('SELECT generation FROM principals WHERE address=?', (address,)).fetchone()
            return row['generation'] if row else 0

    def activate(self, address, project_id, *, task_id=None, expected_generation, credential=None):
        """Trusted activation after launcher verification. Return capability once."""
        positive_id(project_id)
        if address == 'boss' or address == f'chef:{project_id}':
            if task_id is not None:
                raise BrokerError('invalid_identity')
        else:
            check(address, ADDRESS)
            if not address.startswith('cook:'):
                raise BrokerError('invalid_identity')
            positive_id(int(address.split(':')[1]))
            positive_id(task_id)
        if type(expected_generation) is not int or not 0 <= expected_generation < 2**63 - 1:
            raise BrokerError('invalid_identity')
        if credential is None:
            credential = secrets.token_hex(32)
        check(credential, TOKEN)
        credential_hash = digest(credential)
        generation = expected_generation + 1
        with self.transaction() as conn:
            principal = conn.execute('SELECT * FROM principals WHERE address=?', (address,)).fetchone()
            if principal:
                if (principal['project_id'], principal['task_id']) != (project_id, task_id):
                    raise BrokerError('identity_conflict')
                if principal['credential_hash'] == credential_hash:
                    return {'generation': principal['generation'], 'credential': credential}
                if principal['generation'] != expected_generation:
                    raise BrokerError('identity_conflict')
                conn.execute('UPDATE principals SET generation=?, credential_hash=? WHERE address=?',
                             (generation, credential_hash, address))
            else:
                existing_chef = task_id is None and conn.execute(
                    'SELECT 1 FROM principals WHERE project_id=? AND task_id IS NULL', (project_id,)).fetchone()
                if expected_generation != 0 or existing_chef:
                    raise BrokerError('identity_conflict')
                conn.execute('INSERT INTO principals VALUES (?, ?, ?, ?, ?)',
                             (address, project_id, task_id, generation, credential_hash))
            self.event(conn, int(time.time()), 'activated', address)
        return {'generation': generation, 'credential': credential}

    def revoke(self, address, *, expected_generation):
        """Trusted session retirement. Preserve the address and mailbox."""
        check(address, ADDRESS)
        positive_id(expected_generation)
        with self.transaction() as conn:
            principal = conn.execute('SELECT * FROM principals WHERE address=?', (address,)).fetchone()
            if (principal and principal['generation'] == expected_generation + 1
                    and principal['credential_hash'] is None):
                return
            if (not principal or principal['generation'] != expected_generation
                    or principal['credential_hash'] is None or expected_generation == 2**63 - 1):
                raise BrokerError('identity_conflict')
            conn.execute('UPDATE principals SET generation=generation+1, credential_hash=NULL WHERE address=?',
                         (address,))
            self.event(conn, int(time.time()), 'revoked', address)

    @staticmethod
    def authenticate(conn, credential):
        if not isinstance(credential, str) or not TOKEN.fullmatch(credential):
            raise BrokerError('unauthorized')
        principal = conn.execute('SELECT * FROM principals WHERE credential_hash=?',
                                 (digest(credential),)).fetchone()
        if not principal:
            raise BrokerError('unauthorized')
        return principal

    @staticmethod
    def cross_project(sender, recipient):
        if not sender or not recipient or sender['address'] == recipient['address']:
            raise BrokerError('route_unavailable')
        cross = sender['project_id'] != recipient['project_id']
        if cross and (sender['task_id'] is not None or recipient['task_id'] is not None):
            raise BrokerError('route_unavailable')
        return cross

    @staticmethod
    def routes(conn, sender, recipient):
        target = conn.execute('SELECT * FROM principals WHERE address=?', (recipient,)).fetchone()
        return Broker.cross_project(sender, target)

    def approve_change(self, sender, recipient, request_key, body):
        """Trusted operator adapter only, after explicit consent to this exact envelope."""
        check(sender, ADDRESS)
        validate_message(recipient, request_key, 'change_request', body)
        with self.transaction() as conn:
            principal = conn.execute('SELECT * FROM principals WHERE address=?', (sender,)).fetchone()
            if not self.routes(conn, principal, recipient):
                raise BrokerError('approval_not_applicable')
            approval_id = secrets.token_hex(16)
            now = int(time.time())
            conn.execute('''INSERT INTO approvals(id, sender, recipient, request_key, payload_hash, expires)
                VALUES (?, ?, ?, ?, ?, ?)''',
                         (approval_id, sender, recipient, request_key, digest(body), now + APPROVAL_SECONDS))
            self.event(conn, now, 'approved', approval_id=approval_id)
            return approval_id

    def send(self, credential, recipient, request_key, kind, body, *, approval_id=None):
        validate_message(recipient, request_key, kind, body)
        if approval_id is not None:
            check(approval_id, IDENTIFIER)
        with self.transaction() as conn:
            sender = self.authenticate(conn, credential)
            address = sender['address']
            previous = conn.execute('SELECT * FROM messages WHERE sender=? AND request_key=?',
                                    (address, request_key)).fetchone()
            if previous:
                if (previous['recipient'], previous['kind'], previous['body'], previous['approval_id']) != (
                        recipient, kind, body, approval_id):
                    raise BrokerError('idempotency_conflict')
                return {'id': previous['id']}

            cross = self.routes(conn, sender, recipient)
            now = int(time.time())
            if cross and kind == 'change_request':
                cursor = conn.execute('''UPDATE approvals SET used=1 WHERE id=? AND sender=? AND recipient=?
                    AND request_key=? AND payload_hash=? AND expires>? AND used=0''',
                                      (approval_id, address, recipient, request_key, digest(body), now))
                if cursor.rowcount != 1:
                    self.event(conn, now, 'approval_required', address)
                    # Persist the refusal while keeping approval lookup details private.
                    conn.commit()
                    raise BrokerError('approval_required')
            elif approval_id is not None:
                raise BrokerError('approval_not_applicable')
            message_id = secrets.token_hex(16)
            conn.execute('''INSERT INTO messages(id, sender, recipient, request_key, kind, body, approval_id, queued_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                         (message_id, address, recipient, request_key, kind, body, approval_id, now))
            self.event(conn, now, 'queued', address, message_id, approval_id)
            return {'id': message_id}

    def receive(self, credential):
        with self.transaction() as conn:
            recipient = self.authenticate(conn, credential)
            address, generation = recipient['address'], recipient['generation']
            now = int(time.time())
            message = conn.execute(f'''SELECT m.*, s.project_id AS sender_project
                FROM messages m JOIN principals s ON s.address=m.sender
                WHERE {READY} ORDER BY m.sequence LIMIT 1''', (address, now, generation)).fetchone()
            if message is None:
                return None
            receipt = secrets.token_hex(32)
            lease_until = now + LEASE_SECONDS
            conn.execute('''UPDATE messages SET attempts=attempts+1, lease_hash=?, lease_generation=?, lease_until=?
                WHERE id=?''', (digest(receipt), generation, lease_until, message['id']))
            self.event(conn, now, 'leased', address, message['id'])
            return dict(id=message['id'], sender=message['sender'], recipient=address,
                        sender_project=message['sender_project'], recipient_project=recipient['project_id'],
                        kind=message['kind'], body=message['body'], receipt=receipt, lease_until=lease_until,
                        approved=message['approval_id'] is not None, attempt=message['attempts'] + 1)

    def pending(self, credential):
        """Signal deliverable mail without exposing metadata or taking a lease."""
        with self.transaction() as conn:
            recipient = self.authenticate(conn, credential)
            return conn.execute(f'SELECT 1 FROM messages m WHERE {READY} LIMIT 1',
                                (recipient['address'], int(time.time()), recipient['generation'])).fetchone() is not None

    def delivery_project(self, credential, message_id):
        """Find the project with outstanding mail after a verified send."""
        with self.transaction() as conn:
            sender = self.authenticate(conn, credential)
            row = conn.execute('''SELECT p.project_id FROM messages m
                JOIN principals p ON p.address=m.recipient
                WHERE m.id=? AND m.sender=? AND m.acknowledged_at IS NULL''',
                               (message_id, sender['address'])).fetchone()
            return row['project_id'] if row else None

    def wake_batches(self, project_id, registry_identity, now):
        """Trusted watcher view. Unread messages are the durable work queue."""
        with self.transaction() as conn:
            return [dict(row) for row in conn.execute(WAKE_BATCHES.format(recipient_filter=''),
                                                      (digest(registry_identity), project_id, now, now))]

    def claim_wake(self, project_id, registry_identity, batch, now):
        """Reserve a delivery attempt before touching Herdr, including after a crash."""
        with self.transaction() as conn:
            current = conn.execute(WAKE_BATCHES.format(recipient_filter='AND p.address=?'),
                                   (digest(registry_identity), project_id, now, batch['address'], now)).fetchone()
            if current is None or current['generation'] != batch['generation']:
                return None
            claim = (*current, now + WAKE_RETRY_SECONDS)
            conn.execute('''INSERT OR REPLACE INTO wake_attempts VALUES (?, ?, ?, ?)''',
                         claim)
            return claim

    def retry_refused_wake(self, claim, now):
        """Shorten backoff only if the refused attempt still owns this reservation."""
        with self.transaction() as conn:
            conn.execute('''UPDATE wake_attempts SET retry_at=min(retry_at, ?)
                WHERE recipient=? AND generation=? AND through_sequence=? AND retry_at=?''',
                         (now + WAKE_REFUSAL_RETRY_SECONDS, *claim))

    def peers(self, credential):
        with self.transaction() as conn:
            actor = self.authenticate(conn, credential)
            return [dict(row) for row in conn.execute('''SELECT address, project_id, task_id FROM principals
                WHERE address!=? AND (project_id=? OR (task_id IS NULL AND ? IS NULL))
                ORDER BY project_id, task_id IS NOT NULL, address''',
                (actor['address'], actor['project_id'], actor['task_id']))]

    def acknowledge(self, credential, message_id, receipt):
        check(message_id, IDENTIFIER)
        check(receipt, TOKEN)
        with self.transaction() as conn:
            recipient = self.authenticate(conn, credential)
            message = conn.execute('SELECT * FROM messages WHERE id=? AND recipient=?',
                                   (message_id, recipient['address'])).fetchone()
            if not message or (message['lease_generation'] != recipient['generation']
                               or not secrets.compare_digest(message['lease_hash'] or '', digest(receipt))):
                raise BrokerError('receipt_unavailable')
            now = int(time.time())
            if message['acknowledged_at'] is None:
                if message['lease_until'] <= now:
                    raise BrokerError('receipt_unavailable')
                conn.execute('UPDATE messages SET acknowledged_at=? WHERE id=?', (now, message_id))
                self.event(conn, now, 'acknowledged', recipient['address'], message_id)
            return {'id': message_id, 'state': 'acknowledged'}

    def status(self, credential, message_id):
        check(message_id, IDENTIFIER)
        with self.transaction() as conn:
            sender = self.authenticate(conn, credential)
            message = conn.execute('''SELECT m.id, m.queued_at, m.attempts, m.acknowledged_at,
                m.lease_until, m.lease_generation, r.generation, r.credential_hash IS NOT NULL AS active
                FROM messages m JOIN principals r ON r.address=m.recipient
                WHERE m.id=? AND m.sender=?''', (message_id, sender['address'])).fetchone()
            if not message:
                raise BrokerError('message_unavailable')
            state = 'queued'
            if message['acknowledged_at'] is not None:
                state = 'acknowledged'
            elif (message['active'] and message['lease_generation'] == message['generation']
                  and message['lease_until'] > int(time.time())):
                state = 'leased'
            return {key: message[key] for key in ('id', 'attempts', 'queued_at', 'acknowledged_at')} | {'state': state}


# This is the agent-facing allowlist for both CLI and trusted MCP adapters.
OPERATIONS = {
    'send': (('recipient', 'request_key', 'kind', 'body'), ('approval_id',)),
    'receive': ((), ()),
    'acknowledge': (('message_id', 'receipt'), ()),
    'status': (('message_id',), ()),
    'pending': ((), ()),
    'peers': ((), ()),
}


def dispatch(broker, credential, request):
    if not isinstance(request, dict) or not isinstance(request.get('operation'), str):
        raise BrokerError('invalid_request')
    operation = request['operation']
    if operation not in OPERATIONS:
        raise BrokerError('invalid_request')
    required, optional = OPERATIONS[operation]
    arguments = request.keys() - {'operation'}
    if not set(required) <= arguments <= set(required + optional):
        raise BrokerError('invalid_request')
    return getattr(broker, operation)(credential, **{key: request[key] for key in arguments})


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BrokerError('invalid_request')
    return result


def read_request(stream):
    raw = stream.read(120001)
    if len(raw) > 120000:
        raise BrokerError('invalid_request')
    try:
        request = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError, RecursionError):
        raise BrokerError('invalid_request') from None
    if not isinstance(request, dict) or request.keys() != {'credential', 'request'}:
        raise BrokerError('invalid_request')
    return request
