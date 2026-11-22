"""Additive registry records for project review policy, submitted trees and attempts."""
import json
from pathlib import Path

from ltc_harness import resolve_route


MODES = ('off', 'advisory', 'required')
HARNESSES = ('codex', 'claude')
DEFAULT_PROFILE = 'routine'
DEFAULT_HARNESS = 'claude'
CONFIG = Path(__file__).resolve().parent.parent / 'config.json'
SOURCE_ROLES = ('generic', 'designer', 'developer')


def reviewer_route(profile, harness):
    if harness not in HARNESSES:
        raise ValueError('Choose codex or claude for independent review')
    config = json.loads(CONFIG.read_text(encoding='utf-8'))
    route = resolve_route(config, profile, harness)
    route.validate()
    return route


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def policy(conn, project_id):
    if has_table(conn, 'cook_review_policy'):
        row = conn.execute('SELECT * FROM cook_review_policy WHERE project_id=?',
                           (project_id,)).fetchone()
        if row:
            saved = dict(row)
            return {'mode': saved['mode'], 'profile': saved['profile'],
                    'harness': saved.get('harness', DEFAULT_HARNESS)}
    return {'mode': 'off', 'profile': DEFAULT_PROFILE, 'harness': DEFAULT_HARNESS}


def configure(conn, project_id, mode, profile, harness):
    conn.execute("""CREATE TABLE IF NOT EXISTS cook_review_policy (
        project_id INTEGER PRIMARY KEY REFERENCES projects(id),
        mode TEXT NOT NULL CHECK(mode IN ('off','advisory','required')), profile TEXT NOT NULL,
        harness TEXT NOT NULL DEFAULT 'claude' CHECK(harness IN ('codex','claude')))""")
    ensure_harness(conn, 'cook_review_policy')
    conn.execute("""INSERT INTO cook_review_policy(project_id,mode,profile,harness) VALUES (?,?,?,?)
        ON CONFLICT(project_id) DO UPDATE SET mode=excluded.mode,profile=excluded.profile,harness=excluded.harness""",
                 (project_id, mode, profile, harness))


def ensure_harness(conn, table):
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    if 'harness' not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN harness TEXT NOT NULL DEFAULT 'claude' "
                     "CHECK(harness IN ('codex','claude'))")
    return columns


def submitted_tree(conn, report_id):
    if has_table(conn, 'cook_review_sources'):
        row = conn.execute('SELECT source_tree FROM cook_review_sources WHERE report_id=?', (report_id,)).fetchone()
        if row:
            return row[0]
    return None


def bind_source(conn, report_id, source_tree):
    conn.execute("""CREATE TABLE IF NOT EXISTS cook_review_sources (
        report_id INTEGER PRIMARY KEY REFERENCES cook_reports(id), source_tree TEXT NOT NULL)""")
    conn.execute('INSERT INTO cook_review_sources VALUES (?,?)', (report_id, source_tree))


def ensure_attempts(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS cook_review_attempts (
        id INTEGER PRIMARY KEY, report_id INTEGER NOT NULL REFERENCES cook_review_sources(report_id),
        session_id TEXT NOT NULL UNIQUE, profile TEXT NOT NULL, model TEXT, reasoning_effort TEXT,
        base TEXT NOT NULL, source_tree TEXT NOT NULL, evidence_sha256 TEXT,
        state TEXT NOT NULL CHECK(state IN ('running','completed','failed')), reason TEXT, result TEXT,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT,
        harness TEXT NOT NULL DEFAULT 'claude' CHECK(harness IN ('codex','claude')), native_session_id TEXT)""")
    conn.execute('CREATE INDEX IF NOT EXISTS cook_review_attempts_report ON cook_review_attempts(report_id,id)')
    if 'native_session_id' not in ensure_harness(conn, 'cook_review_attempts'):
        conn.execute('ALTER TABLE cook_review_attempts ADD COLUMN native_session_id TEXT')


def latest_attempt(conn, report_id):
    if has_table(conn, 'cook_review_attempts'):
        row = conn.execute('SELECT * FROM cook_review_attempts WHERE report_id=? ORDER BY id DESC LIMIT 1',
                           (report_id,)).fetchone()
        if row:
            result = dict(row)
            result.setdefault('harness', DEFAULT_HARNESS)
            result.setdefault('native_session_id', None)
            if result['harness'] == 'claude' and result['state'] == 'completed' and not result.get('native_session_id'):
                result['native_session_id'] = result['session_id']
            if result['result'] is not None:
                result['result'] = json.loads(result['result'])
            return result
    return None


def describe_report(conn, project_id, report):
    mode = policy(conn, project_id)['mode']
    tree = submitted_tree(conn, report['id'])
    if tree or mode != 'off':
        report.update(source_tree=tree, review_mode=mode)
    return report


def check_acceptance(conn, project_id, report_id, tree, base):
    source = submitted_tree(conn, report_id)
    if source is not None and source != tree:
        raise ValueError('Acceptance tree differs from the Cook report snapshot')
    if policy(conn, project_id)['mode'] == 'required':
        review = latest_attempt(conn, report_id)
        if not (source == tree and review and review['state'] == 'completed'
                and review['source_tree'] == tree and review['base'] == base):
            raise ValueError('Project requires a completed independent review of the accepted report and tree')
