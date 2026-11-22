"""Trusted, bounded session attribution for reconciled Usage observations."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import blake2s
from math import isfinite
from pathlib import Path
import sqlite3


def identifier(value):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError('missing identifier')
    return blake2s(value.encode(), digest_size=16).digest()


def instant(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing timezone')
    seconds = stamp.timestamp()
    datetime.fromtimestamp(seconds)  # Check the dashboard's local calendar range.
    return seconds


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


TABLE = 'usage_attribution_v1'
HARNESSES = ('Codex', 'Claude Code')


def ensure_attribution(conn):
    """Add only the Usage table, within the trusted producer's transaction."""
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        receipt BLOB PRIMARY KEY NOT NULL CHECK(length(receipt) = 16),
        project_id INTEGER NOT NULL REFERENCES projects(id),
        member_id INTEGER,
        harness TEXT NOT NULL CHECK(harness IN ('Codex', 'Claude Code')),
        session BLOB NOT NULL CHECK(length(session) = 16),
        generation BLOB NOT NULL CHECK(length(generation) = 16),
        predecessor BLOB CHECK(predecessor IS NULL OR length(predecessor) = 16),
        first_response BLOB NOT NULL CHECK(length(first_response) = 16),
        starts_at REAL NOT NULL,
        ends_before REAL NOT NULL CHECK(ends_before > starts_at),
        CHECK(predecessor IS NULL OR predecessor != generation)
    )""")
    conn.execute(f'CREATE INDEX IF NOT EXISTS usage_attribution_v1_session ON {TABLE}(harness, session)')


def valid_member(conn, project_id, member_id):
    return member_id is None or conn.execute(
        'SELECT 1 FROM project_members WHERE id=? AND project_id=?', (member_id, project_id)).fetchone()


def record_range(conn, *, receipt, project_id, member_id, harness, session, generation,
                 first_response, starts_at, ends_before, predecessor=None):
    """Store an immutable verified range. The caller owns the transaction and trust checks."""
    if not conn.in_transaction:
        raise ValueError('Usage evidence requires a transaction')
    if (type(project_id) is not int or member_id is not None and type(member_id) is not int
            or not conn.execute('SELECT 1 FROM projects WHERE id=?', (project_id,)).fetchone()
            or not valid_member(conn, project_id, member_id)):
        raise ValueError('Unverified project membership')
    values = (identifier(receipt), project_id, member_id, harness, identifier(session),
              identifier(generation), identifier(predecessor) if predecessor is not None else None,
              identifier(first_response), instant(starts_at), instant(ends_before))
    ensure_attribution(conn)
    conn.execute(f"""INSERT INTO {TABLE}
        (receipt, project_id, member_id, harness, session, generation, predecessor, first_response, starts_at, ends_before)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(receipt) DO NOTHING""", values)
    saved = conn.execute(f'SELECT * FROM {TABLE} WHERE receipt=?', (values[0],)).fetchone()
    if tuple(saved) != values:
        raise ValueError('Usage evidence ID already has different metadata')


@dataclass(frozen=True)
class Range:
    project: int
    first_response: bytes
    start: float
    end: float


class Attribution:
    def __init__(self, state):
        self.state = state
        self.projects = {}
        self.ranges = defaultdict(list)

    @classmethod
    def load(cls, path):
        if path is None:
            return cls('disabled')
        try:
            with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
                conn.execute('BEGIN')  # Keep projects and membership in one read snapshot.
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
                    return cls('no_evidence')
                result = cls('available')
                for project, name, member, harness, session, first, start, end in conn.execute(f"""
                    SELECT a.project_id, p.name, a.member_id, a.harness, a.session,
                           a.first_response, a.starts_at, a.ends_before
                    FROM {TABLE} a LEFT JOIN projects p ON p.id=a.project_id
                """):
                    if (not isinstance(name, str) or not name or harness not in HARNESSES
                            or any(not isinstance(value, bytes) or len(value) != 16 for value in (session, first))
                            or not (isfinite(start) and isfinite(end) and start < end)
                            or not valid_member(conn, project, member)):
                        return cls('unavailable')
                    result.projects[project] = name
                    result.ranges[harness, session].append(Range(project, first, start, end))
                return result if result.projects else cls('no_evidence')
        except (OSError, sqlite3.Error, TypeError):
            return cls('unavailable')

    def assign(self, harness, owner, response, start, end):
        if not response:
            return None, 'legacy_counter'
        if not owner:
            return None, 'missing_session_identity'
        if self.state != 'available':
            return None, 'evidence_unavailable' if self.state == 'unavailable' else 'no_evidence'
        ranges = [item for item in self.ranges.get((harness, owner), ())
                  if item.start <= end and start < item.end]
        if len(ranges) > 1:
            return None, 'conflicting_evidence'
        if ranges:
            item = ranges[0]
            if end < item.end and (start > item.start or (start == item.start and response == item.first_response)):
                return item.project, None
            return None, 'unverified_boundary'
        return None, 'no_verified_range'
